"""Grouped SettingSpec definitions for runtime settings.

Each submodule defines a SPECS tuple of SettingSpec describing one logical
settings group. Import here and flatten so smart_ai_router.settings can pull in
all groups without knowing their internal names.
"""
from __future__ import annotations

from typing import Tuple

from smart_ai_router.settings import SettingSpec  # type: ignore  # cyclic import

# Import every group's SettingSpec list. Keep import order matching the UI order
# established in the original monolithic settings.py so nothing moves around for
# existing users.
from .agent_tools import SPECS as _AGENT_TOOLS_SPECS

# When additional groups are split out, list them above and extend the SPECS
# aggregation below.

SPECS: Tuple[SettingSpec, ...] = (
    *_AGENT_TOOLS_SPECS,
)
