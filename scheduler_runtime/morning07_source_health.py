"""One nonsecret cohort-selection readback; not an admission decision."""

import json
import logging
from os import environ

FIELD = "MORNING07_UNIFIED_SOURCE_ENABLED"


def enabled(settings=None, environment=None):
    if settings is not None:
        value = getattr(settings, FIELD, False)
        return value if isinstance(value, bool) else None
    environment = environ if environment is None else environment
    value = environment.get(FIELD, "false")
    if isinstance(value, str):
        if value.strip().casefold() in {"1", "true", "yes", "on"}:
            return True
        if value.strip().casefold() in {"0", "false", "no", "off"}:
            return False
    return None


def log_snapshot(role, settings=None):
    if role not in {"worker", "beat"}:
        raise ValueError("Unsupported morning source health role")
    logging.getLogger(__name__).info(
        "LSA_S07_SOURCE_HEALTH %s",
        json.dumps({"role": role, "enabled": enabled(settings=settings)}, sort_keys=True),
    )
