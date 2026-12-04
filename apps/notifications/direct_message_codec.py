"""Canonical JSON and finite identifiers for the direct message wire."""

import hashlib
import json
import re
from datetime import datetime

HEX = re.compile(r"[0-9a-f]{64}")


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def sha(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def text(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and not any(ord(c) < 32 for c in value)


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("result_time_invalid")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("result_time_not_aware")
    return stamp.timestamp()
