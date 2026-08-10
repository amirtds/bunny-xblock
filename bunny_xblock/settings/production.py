"""
Production settings hook applied by Open edX's plugin loader (see apps.py).

This stage exists because Open edX's CSP settings arrive from the deployment's
YAML during PRODUCTION settings load, after the COMMON stage has already run.
Patching from `settings/common.py` therefore reads `None` and no-ops on every
real deployment, which is exactly the bug this file fixes.
"""

from ._csp import patch_enforced_csp


def plugin_settings(settings):  # pragma: no cover — side-effect on a settings module
    """Open edX calls this with the live settings module after YAML is applied."""
    patch_enforced_csp(settings)
