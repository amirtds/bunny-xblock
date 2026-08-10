"""
Common settings hook applied by Open edX's plugin loader (see apps.py).

Open edX's own CSP settings are not available at this stage: they come from the
deployment YAML during PRODUCTION settings load. That patching therefore lives
in `settings/production.py`.

What remains here is the django-csp path, for the rare deployment that has
added django-csp itself. Open edX does not ship it, so on a stock install this
is a no-op by design rather than by accident.
"""

from ._csp import BUNNY_CDN_HOST, BUNNY_EMBED_HOST, BUNNY_UPLOAD_HOST

_DJANGO_CSP_DIRECTIVES = (
    ("CSP_FRAME_SRC", BUNNY_EMBED_HOST),
    ("CSP_CONNECT_SRC", BUNNY_UPLOAD_HOST),
    ("CSP_IMG_SRC", BUNNY_CDN_HOST),
)


def plugin_settings(settings):  # pragma: no cover — side-effect on a settings module
    """
    Extend django-csp's per-directive settings when they exist.

    Only touches directives the deployment already defines, so an operator who
    never configured django-csp is left exactly as they were.
    """
    for name, host in _DJANGO_CSP_DIRECTIVES:
        existing = getattr(settings, name, None)
        if existing is None:
            continue
        if isinstance(existing, (list, tuple)):
            if host not in existing:
                setattr(settings, name, list(existing) + [host])
        elif isinstance(existing, set):
            existing.add(host)
        # else: unrecognised shape — leave alone rather than break the boot.
