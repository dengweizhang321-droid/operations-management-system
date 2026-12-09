"""Daily model dispatch ceilings, read from the environment on every call.

Kept out of Django settings on purpose; invalid values fall back to the default and warn once.
A ceiling of None means unlimited: the per-owner ceiling defaults to unlimited (the user
decided not to cap any single account), and any of the three can be set to unlimited via
the env value "0", "unlimited" or "none" (case-insensitive).
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

DEFAULTS = {
    "TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": 4000,
    "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_OWNER": None,
    "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_MODEL": 4000,
}
MINIMUM, MAXIMUM = 1, 100_000
_UNLIMITED_WORDS = {"unlimited", "none"}
_warned: set[str] = set()


def limit(name: str) -> int | None:
    default = DEFAULTS[name]
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    stripped = raw.strip()
    if stripped == "0" or stripped.lower() in _UNLIMITED_WORDS:
        return None
    try:
        value = int(stripped)
    except ValueError:
        value = None
    if value is None or not MINIMUM <= value <= MAXIMUM:
        if name not in _warned:
            _warned.add(name)
            logger.warning("%s=%r is invalid (integer %d-%d expected); using default %r", name, raw, MINIMUM, MAXIMUM, default)
        return default
    return value
