"""Opt-in synthetic actual-code Source13 exports for offline n8n parity."""

import json
import os
from pathlib import Path


def export(name, value):
    destination = os.environ.get("DIRECT_SITE_EXPORT")
    if destination:
        path = Path(destination)
        path.mkdir(parents=True, exist_ok=True)
        (path / (name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf8"
        )
