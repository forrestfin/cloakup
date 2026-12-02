"""BOSS直聘 access hooks: login, verification and risk checks forwarded to the existing `access.boss_*` functions.

`host_pattern` is defined here without importing `access` so `access` can build `RISK_RECORDER` from it; the hooks are
resolved lazily (PEP 562) at attribute access time, which avoids the import cycle and keeps monkeypatches on `access` effective."""
from __future__ import annotations

host_pattern=r'(^|\.)zhipin\.com$'

_FORWARD={'is_url':'is_boss_url','login_required':'boss_login_required','verification_required':'boss_verification_required','access_ready':'boss_access_ready',
    'risk_notice':'boss_risk_notice','risk_source':'boss_risk_source','risk_suspect':'boss_risk_suspect','can_recover_login':'can_recover_login'}

def __getattr__(name):
    if name in _FORWARD:
        from . import access
        return getattr(access,_FORWARD[name])
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')

def __dir__():return sorted([*globals(),*_FORWARD])
