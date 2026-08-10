"""
Helpers for talking to the Bunny.net Stream API.

Direct Python port of ``cubite/app/lib/bunny.ts`` — kept line-for-line where
possible so anyone who has worked on the upstream Cubite integration recognises
the shapes. Notable differences:

- Single-tenant. The Cubite version is per-site; here a singleton
  :class:`BunnyConfiguration` holds the one Bunny library credentials per
  Open edX instance.
- Uses ``requests`` (sync) instead of ``fetch`` (async). API call sites are
  rare enough that a thread pool isn't worth the complexity.
- Status-code-to-HTTP translation happens in ``views.py`` / ``webhooks.py``
  rather than here — keeps this module Django-independent enough to unit-test.

API docs: https://docs.bunny.net/reference/api-overview
"""

from __future__ import annotations

import hashlib
import logging
import time
import urllib.parse
from dataclasses import dataclass
from typing import Optional

import requests

from .models import BunnyConfiguration

log = logging.getLogger(__name__)

# --- Constants ----------------------------------------------------------------

BUNNY_BASE = "https://video.bunnycdn.com"
BUNNY_EMBED_BASE = "https://iframe.mediadelivery.net/embed"

# Default embed-URL TTL. Long enough that a cached LMS page keeps playing for a
# normal session but short enough that a leaked URL has a narrow window. 6h
# matches Bunny's "Media Cage" recommended range.
EMBED_TTL_SECONDS = 6 * 60 * 60

# TUS upload signature TTL — 1 hour is plenty for any single-file upload and
# the signature is per-video, so concurrent uploads each get their own.
TUS_TTL_SECONDS = 60 * 60

# Internal status strings. Match Cubite's BunnyVideoStatus union.
STATUS_PENDING = "pending"
STATUS_UPLOADED = "uploaded"
STATUS_ENCODING = "encoding"
STATUS_READY = "ready"
STATUS_FAILED = "failed"


# --- Errors -------------------------------------------------------------------


class BunnyNotConfiguredError(Exception):
    """Raised when the BunnyConfiguration singleton is missing or incomplete."""

    def __init__(self) -> None:
        super().__init__("Bunny Stream has not been configured for this Open edX instance.")


class BunnyKeyUndecryptableError(Exception):
    """
    Raised when the encrypted API key fails to decrypt — typically a
    rotated ``SECRET_KEY`` or a corrupted ciphertext blob. Distinct from
    :class:`BunnyNotConfiguredError` so the UI can show "re-enter your key"
    instead of the misleading "not configured".
    """

    def __init__(self) -> None:
        super().__init__("Stored Bunny API key could not be decrypted. Re-enter it in Django admin.")


class BunnyAPIError(Exception):
    """Generic upstream Bunny error. Holds the HTTP status for the view layer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# --- Config -------------------------------------------------------------------


@dataclass(frozen=True)
class BunnyConfig:
    """Plaintext-decrypted Bunny credentials. Never persisted."""

    library_id: str
    api_key: str
    cdn_hostname: Optional[str]
    security_key: Optional[str]


def load_config() -> BunnyConfig:
    """
    Read the BunnyConfiguration singleton and return a decrypted config.

    Raises :class:`BunnyNotConfiguredError` when the row is missing or
    library_id/api_key aren't set. Raises :class:`BunnyKeyUndecryptableError`
    when the API key ciphertext can't be decrypted (most likely cause is a
    rotated Django ``SECRET_KEY``).
    """
    cfg_row = BunnyConfiguration.load()
    if not cfg_row.library_id or not cfg_row.has_api_key:
        raise BunnyNotConfiguredError()

    api_key = cfg_row.get_api_key()
    if not api_key:
        raise BunnyKeyUndecryptableError()

    # Security key is optional. If decryption fails, treat as absent and fall
    # back to unsigned URLs — refusing to play would be worse UX than degrading
    # to "works only if token auth is off in Bunny's dashboard".
    security_key = cfg_row.get_security_key() or None

    return BunnyConfig(
        library_id=cfg_row.library_id,
        api_key=api_key,
        cdn_hostname=cfg_row.cdn_hostname or None,
        security_key=security_key,
    )


# --- HTTP helpers -------------------------------------------------------------


def _request(cfg: BunnyConfig, method: str, path: str, *, json_body=None) -> requests.Response:
    headers = {"AccessKey": cfg.api_key, "Accept": "application/json"}
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    return requests.request(
        method,
        f"{BUNNY_BASE}{path}",
        headers=headers,
        json=json_body,
        timeout=15,
    )


def create_bunny_video(cfg: BunnyConfig, title: str) -> str:
    """Create a video record on Bunny and return its guid."""
    res = _request(cfg, "POST", f"/library/{cfg.library_id}/videos", json_body={"title": title})
    if not res.ok:
        raise BunnyAPIError(res.status_code, f"Bunny createVideo failed ({res.status_code}): {res.text[:200]}")
    data = res.json()
    guid = data.get("guid")
    if not guid:
        raise BunnyAPIError(502, "Bunny createVideo returned no guid")
    return guid


def get_bunny_video(cfg: BunnyConfig, guid: str) -> Optional[dict]:
    """Fetch video metadata. Returns None on 404 (Bunny doesn't know it)."""
    res = _request(cfg, "GET", f"/library/{cfg.library_id}/videos/{guid}")
    if res.status_code == 404:
        return None
    if not res.ok:
        raise BunnyAPIError(res.status_code, f"Bunny getVideo failed ({res.status_code}): {res.text[:200]}")
    return res.json()


def update_bunny_video(cfg: BunnyConfig, guid: str, *, title: Optional[str] = None) -> None:
    payload: dict = {}
    if title is not None:
        payload["title"] = title
    if not payload:
        return
    res = _request(cfg, "POST", f"/library/{cfg.library_id}/videos/{guid}", json_body=payload)
    if not res.ok:
        raise BunnyAPIError(res.status_code, f"Bunny updateVideo failed ({res.status_code}): {res.text[:200]}")


def delete_bunny_video(cfg: BunnyConfig, guid: str) -> None:
    res = _request(cfg, "DELETE", f"/library/{cfg.library_id}/videos/{guid}")
    if not res.ok and res.status_code != 404:
        raise BunnyAPIError(res.status_code, f"Bunny deleteVideo failed ({res.status_code}): {res.text[:200]}")


def list_bunny_captions(cfg: BunnyConfig, guid: str) -> list:
    """
    Return the list of captions attached to a video.

    Bunny exposes captions as part of the GET-video response under the
    ``captions`` array. Each item has ``srclang`` (e.g. ``en``), ``label``
    (display name), and an internal CDN URL. We hand the array back as-is
    so the caller can render it without knowing Bunny's shape.
    """
    meta = get_bunny_video(cfg, guid)
    if not meta:
        return []
    captions = meta.get("captions") or []
    # Normalize to lowercase keys for the UI — Bunny mixes camelCase and
    # PascalCase across endpoints.
    out = []
    for c in captions:
        if not isinstance(c, dict):
            continue
        out.append({
            "srclang": c.get("srclang") or c.get("Srclang") or "",
            "label": c.get("label") or c.get("Label") or "",
        })
    return out


def upload_bunny_caption(
    cfg: BunnyConfig, guid: str, srclang: str, label: str, vtt_bytes: bytes
) -> None:
    """
    Attach a VTT caption to a video. Bunny accepts the file as a
    base64-encoded ``captionsFile`` field in the JSON body — odd but
    documented.

    Endpoint:
        POST /library/{libraryId}/videos/{videoId}/captions/{srclang}
        body: { "srclang", "label", "captionsFile": base64(vtt) }
    """
    import base64

    payload = {
        "srclang": srclang,
        "label": label or srclang.upper(),
        "captionsFile": base64.b64encode(vtt_bytes).decode("ascii"),
    }
    url = f"{BUNNY_BASE}/library/{cfg.library_id}/videos/{guid}/captions/{srclang}"
    res = requests.post(
        url,
        headers={
            "AccessKey": cfg.api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=30,
    )
    if not res.ok:
        raise BunnyAPIError(
            res.status_code,
            f"Bunny uploadCaption failed ({res.status_code}): {res.text[:200]}",
        )


def delete_bunny_caption(cfg: BunnyConfig, guid: str, srclang: str) -> None:
    """Remove a caption track. ``srclang`` is the BCP-47 code used at upload."""
    url = f"{BUNNY_BASE}/library/{cfg.library_id}/videos/{guid}/captions/{srclang}"
    res = requests.delete(
        url,
        headers={"AccessKey": cfg.api_key, "Accept": "application/json"},
        timeout=15,
    )
    if not res.ok and res.status_code != 404:
        raise BunnyAPIError(
            res.status_code,
            f"Bunny deleteCaption failed ({res.status_code}): {res.text[:200]}",
        )


def transcribe_bunny_video(cfg: BunnyConfig, guid: str, language: str = "en", force: bool = False) -> None:
    """
    Ask Bunny to auto-transcribe the video's audio into a caption track.

    Endpoint:
        POST /library/{libraryId}/videos/{videoId}/transcribe
            ?language={BCP-47}&force={true|false}

    Bunny runs ASR asynchronously and adds the result to the video's
    ``captions`` array when complete. The author re-fetches the captions
    list to see it appear.
    """
    url = f"{BUNNY_BASE}/library/{cfg.library_id}/videos/{guid}/transcribe"
    res = requests.post(
        url,
        headers={"AccessKey": cfg.api_key, "Accept": "application/json"},
        params={"language": language, "force": "true" if force else "false"},
        timeout=30,
    )
    if not res.ok:
        raise BunnyAPIError(
            res.status_code,
            f"Bunny transcribe failed ({res.status_code}): {res.text[:200]}",
        )


def get_bunny_chapters(cfg: BunnyConfig, guid: str) -> list:
    """
    Return the chapters stored on a video as a list of dicts with
    ``title``, ``start`` (seconds), ``end`` (seconds).
    """
    meta = get_bunny_video(cfg, guid)
    if not meta:
        return []
    chapters = meta.get("chapters") or []
    out = []
    for ch in chapters:
        if not isinstance(ch, dict):
            continue
        out.append({
            "title": (ch.get("title") or ch.get("Title") or "").strip(),
            "start": int(ch.get("start") or ch.get("Start") or 0),
            "end": int(ch.get("end") or ch.get("End") or 0),
        })
    return out


def set_bunny_chapters(cfg: BunnyConfig, guid: str, chapters: list) -> None:
    """
    Replace the chapter list on a video. Each chapter is
    ``{title: str, start: int, end: int}`` with seconds for ``start`` /
    ``end``. Pass an empty list to clear chapters.

    Endpoint:
        POST /library/{libraryId}/videos/{videoId}
        body: { "chapters": [...] }
    """
    url = f"{BUNNY_BASE}/library/{cfg.library_id}/videos/{guid}"
    res = requests.post(
        url,
        headers={
            "AccessKey": cfg.api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        json={"chapters": chapters},
        timeout=15,
    )
    if not res.ok:
        raise BunnyAPIError(
            res.status_code,
            f"Bunny setChapters failed ({res.status_code}): {res.text[:200]}",
        )


def set_bunny_thumbnail(cfg: BunnyConfig, guid: str, image_bytes: bytes, content_type: str) -> None:
    """
    Upload a custom thumbnail to Bunny.

    Bunny's documented endpoint:
        POST /library/{libraryId}/videos/{videoId}/thumbnail
    with the raw image bytes as the request body. The Content-Type header
    is set to the image's MIME type (image/jpeg, image/png, image/webp).
    """
    url = f"{BUNNY_BASE}/library/{cfg.library_id}/videos/{guid}/thumbnail"
    res = requests.post(
        url,
        headers={
            "AccessKey": cfg.api_key,
            "Accept": "application/json",
            "Content-Type": content_type or "application/octet-stream",
        },
        data=image_bytes,
        timeout=30,
    )
    if not res.ok:
        raise BunnyAPIError(
            res.status_code,
            f"Bunny setThumbnail failed ({res.status_code}): {res.text[:200]}",
        )


# --- Status mapping -----------------------------------------------------------


def map_bunny_status(code: Optional[int]) -> str:
    """
    Bunny video status code → our internal status string.

    0 Created, 1 Uploaded, 2 Processing, 3 Transcoding, 4 Finished,
    5 Error, 6 UploadFailed, 7 JitSegmenting, 8 JitPlaylistsCreated.
    """
    if code == 0:
        return STATUS_PENDING
    if code == 1:
        return STATUS_UPLOADED
    if code in (2, 3, 7):
        return STATUS_ENCODING
    if code in (4, 8):
        return STATUS_READY
    if code in (5, 6):
        return STATUS_FAILED
    return STATUS_PENDING


# --- Thumbnail URL helper -----------------------------------------------------


def bunny_thumbnail_url(cdn_hostname: Optional[str], guid: str, file_name: Optional[str] = None) -> Optional[str]:
    """
    Build the CDN thumbnail URL for a video. Returns None if no CDN hostname
    is configured.
    """
    if not cdn_hostname:
        return None
    host = cdn_hostname.replace("https://", "").replace("http://", "").rstrip("/")
    name = file_name or "thumbnail.jpg"
    return f"https://{host}/{guid}/{name}"


# --- Signing ------------------------------------------------------------------


def sign_tus_upload(cfg: BunnyConfig, video_guid: str, ttl_seconds: int = TUS_TTL_SECONDS) -> dict:
    """
    Generate a TUS upload signature for a single video.

    Bunny's TUS endpoint authenticates each upload with
        AuthorizationSignature = sha256(libraryId + apiKey + expires + videoId)

    The unseparated concatenation is dictated by Bunny's documented scheme —
    do not add separators or change field order, or uploads will 401.
    """
    expires = int(time.time()) + ttl_seconds
    raw = f"{cfg.library_id}{cfg.api_key}{expires}{video_guid}".encode("utf-8")
    signature = hashlib.sha256(raw).hexdigest()
    return {"library_id": cfg.library_id, "expires": expires, "signature": signature}


def sign_embed_url(
    library_id: str,
    guid: str,
    security_key: str,
    ttl_seconds: int = EMBED_TTL_SECONDS,
    extra_query: Optional[dict] = None,
) -> str:
    """
    Sign a Bunny Stream iframe embed URL.

    Bunny's documented Stream token format:
        token = sha256(securityKey + videoId + expirationUnix)  (hex)
    """
    expires = int(time.time()) + ttl_seconds
    raw = f"{security_key}{guid}{expires}".encode("utf-8")
    token = hashlib.sha256(raw).hexdigest()
    params = {"token": token, "expires": str(expires)}
    if extra_query:
        params.update({k: str(v) for k, v in extra_query.items()})
    return f"{BUNNY_EMBED_BASE}/{library_id}/{guid}?{urllib.parse.urlencode(params)}"


def unsigned_embed_url(library_id: str, guid: str, extra_query: Optional[dict] = None) -> str:
    """
    Construct an unsigned Bunny embed URL. Works only if the library has token
    authentication disabled in Bunny's dashboard.
    """
    base = f"{BUNNY_EMBED_BASE}/{library_id}/{guid}"
    if not extra_query:
        return base
    qs = urllib.parse.urlencode({k: str(v) for k, v in extra_query.items()})
    return f"{base}?{qs}" if qs else base


def get_embed_url_for_video(
    guid: str,
    extra_query: Optional[dict] = None,
    library_id: Optional[str] = None,
) -> Optional[str]:
    """
    Server-side: pick the right URL flavour for a given video.

    Resolves the library id, loads the configured security key if any, and
    returns either a signed or unsigned embed URL. Returns ``None`` when the
    video cannot be served from this deployment — callers render an empty state.

    ``library_id`` is the caller's own copy, i.e. the XBlock field that travels
    with the course in OLX. Pass it so imported courses render.

    Config-load errors (BunnyNotConfiguredError, BunnyKeyUndecryptableError) are
    caught here and downgraded to an unsigned URL; nothing propagates out.
    """
    from .models import BunnyVideo, LIBRARY_ID_RE  # local import: app-loading order

    try:
        row = BunnyVideo.objects.get(guid=guid)
    except BunnyVideo.DoesNotExist:
        row = None

    # The DB row is an authoring-time convenience, not the source of truth.
    # OLX carries `guid` and `library_id` on the block itself, but NOT this
    # row, so a course exported from one environment and imported into another
    # has every video present in the XML and absent from the database. Falling
    # back to the caller's library_id is what makes an imported course play;
    # without it every video rendered the "not available yet" empty state.
    #
    # The fallback is validated because, unlike row.library_id, it is authored
    # data arriving from an XML file. It lands unescaped in a URL *path*, where
    # a `/` traverses, a `?` opens the query string early and a `#` truncates
    # the whole signature into a fragment. Bunny library ids are numeric, so
    # LIBRARY_ID_RE (already used on BunnyConfiguration) is the exact shape.
    fallback_library_id = library_id if library_id and LIBRARY_ID_RE.match(library_id) else None
    effective_library_id = (row.library_id if row else None) or fallback_library_id
    if not effective_library_id:
        return None

    try:
        cfg = load_config()
    except (BunnyNotConfiguredError, BunnyKeyUndecryptableError):
        # No usable config — fall back to unsigned. Will only play if Bunny
        # token auth is disabled, but that's better than blank space.
        return unsigned_embed_url(effective_library_id, guid, extra_query)

    # Token auth is per-library: `sign_embed_url` hashes cfg.security_key, which
    # belongs to the CONFIGURED library. Signing a foreign library's video with
    # it yields a token Bunny rejects, so never pretend otherwise.
    if effective_library_id != cfg.library_id:
        if row is None:
            # No row and not our library: this deployment provably cannot serve
            # the video. Keep the block's own "not available yet" copy rather
            # than framing Bunny's 404 page inside the courseware.
            log.warning(
                "[bunny:embed] block points at a library this deployment is not configured for",
                extra={
                    "guid": guid,
                    "block_library_id": effective_library_id,
                    "configured_library_id": cfg.library_id,
                },
            )
            return None
        # A row exists, so the video WAS uploaded here, under a library the
        # deployment has since moved away from. Serve it unsigned: a wrong-key
        # token is worse than none if that old library has token auth off.
        log.warning(
            "[bunny:embed] stored video predates the current library, serving unsigned",
            extra={
                "guid": guid,
                "row_library_id": effective_library_id,
                "configured_library_id": cfg.library_id,
            },
        )
        return unsigned_embed_url(effective_library_id, guid, extra_query)

    if cfg.security_key:
        return sign_embed_url(
            effective_library_id, guid, cfg.security_key, EMBED_TTL_SECONDS, extra_query
        )
    return unsigned_embed_url(effective_library_id, guid, extra_query)
