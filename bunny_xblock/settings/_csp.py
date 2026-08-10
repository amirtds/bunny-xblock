"""
Shared Content Security Policy helpers.

Open edX does NOT ship django-csp. Its CSP comes from
``edx_django_utils.security.csp.middleware``, which reads two whole-policy
strings, ``CSP_STATIC_ENFORCE`` and ``CSP_STATIC_REPORT_ONLY``, rather than
django-csp's per-directive settings.

Those strings are supplied by the deployment's YAML (``lms.yml`` / ``cms.yml``)
and land during the PRODUCTION settings stage, so a hook registered only for
the ``common`` stage sees nothing and silently does nothing. That is why the
patching runs from ``settings/production.py``.

Three hosts matter, and only the first is about playback:

* the player iframe            -> ``frame-src``
* resumable (TUS) uploads      -> ``connect-src``   (Studio authoring)
* poster/thumbnail images      -> ``img-src``       (Studio authoring)

Guiding rule: NEVER tighten a policy the operator wrote. If a directive is
absent and has no governing fallback, the resource was already unrestricted,
so adding an explicit directive would forbid things that used to work. In that
case we leave the policy alone.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

BUNNY_EMBED_HOST = "https://iframe.mediadelivery.net"
BUNNY_UPLOAD_HOST = "https://video.bunnycdn.com"
BUNNY_CDN_HOST = "https://*.b-cdn.net"

# directive -> (hosts, fallback directives consulted by browsers, in order)
# The frame chain is frame-src -> child-src -> default-src; checking only
# frame-src and default-src would silently override an operator's child-src.
REQUIRED_SOURCES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "frame-src": ((BUNNY_EMBED_HOST,), ("child-src", "default-src")),
    "connect-src": ((BUNNY_UPLOAD_HOST,), ("default-src",)),
    "img-src": ((BUNNY_CDN_HOST,), ("default-src",)),
}


def _split(policy: str) -> list[list[str]]:
    """Policy string -> list of directives, each a list of tokens."""
    return [d.split() for d in policy.split(";") if d.strip()]


def _join(directives: list[list[str]]) -> str:
    return "; ".join(" ".join(tokens) for tokens in directives)


def _with_hosts(tokens: list[str], hosts: tuple[str, ...]) -> list[str]:
    """
    Add `hosts` to a directive's token list.

    ``'none'`` is dropped when anything else is present: CSP3 only allows it as
    the sole source expression, so ``frame-src 'none' https://x`` is invalid and
    browsers fall back to error recovery.
    """
    out = [t for t in tokens if t.lower() != "'none'"]
    for host in hosts:
        if host not in out:
            out.append(host)
    return out


def add_bunny_sources(policy: str) -> str:
    """
    Return `policy` with the hosts this XBlock needs allowed.

    Membership is tested per directive, not against the whole string: an
    operator who already allowlisted the host under `img-src` must still get it
    added to `frame-src`.
    """
    if not policy or not policy.strip():
        return policy

    directives = _split(policy)
    names = [d[0].lower() for d in directives]

    for name, (hosts, fallbacks) in REQUIRED_SOURCES.items():
        if name in names:
            idx = names.index(name)
            directives[idx] = [directives[idx][0], *_with_hosts(directives[idx][1:], hosts)]
            continue

        inherited = next(
            (directives[names.index(fb)][1:] for fb in fallbacks if fb in names),
            None,
        )
        if inherited is None:
            # Unrestricted already. Adding the directive would forbid every
            # other embed/connection the operator currently permits.
            continue
        directives.append([name, *_with_hosts(list(inherited), hosts)])
        names.append(name)

    return _join(directives)


def patch_enforced_csp(settings) -> None:
    """
    Extend the ENFORCED policy only.

    ``CSP_STATIC_REPORT_ONLY`` is deliberately left untouched. Operators run a
    report-only policy first precisely to discover what a strict policy would
    break; rewriting it would hide this XBlock's own violations and hand them a
    clean dry-run for a policy that then breaks in production.
    """
    policy = getattr(settings, "CSP_STATIC_ENFORCE", None)
    if not isinstance(policy, str) or not policy.strip():
        return
    patched = add_bunny_sources(policy)
    if patched != policy:
        settings.CSP_STATIC_ENFORCE = patched
        log.info(
            "xblock-bunny extended CSP_STATIC_ENFORCE for %s, %s and %s",
            BUNNY_EMBED_HOST,
            BUNNY_UPLOAD_HOST,
            BUNNY_CDN_HOST,
        )
