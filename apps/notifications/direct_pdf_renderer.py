"""Pure PDF rendering for authenticated Z3 curated source values.

Business/property authority remains in Z3's Source13 + canonical getter path.
The digest checks representation integrity, not financial or SEND permission.
There is no ORM, Root/service dependency, claim, upload or persistence here.
"""

import base64
import hashlib

from apps.reservations.access_guide_pdf_v2 import FIELDS, render_access_guide

from .direct_message_codec import HEX, sha

VERSION = "site01-direct-pdf-render-1"
EXTRA = {"gate_access_instruction", "gate_access_evidence_ref"}


def render(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"contract_version", "language", "values", "values_sha256"}
        or data["contract_version"] != VERSION
        or data["language"] not in {"ar", "en", "fr"}
        or not isinstance(data["values"], dict)
        or set(data["values"]) not in (set(FIELDS), set(FIELDS) | EXTRA)
        or not isinstance(data["values_sha256"], str)
        or not HEX.fullmatch(data["values_sha256"])
        or sha(data["values"]) != data["values_sha256"]
    ):
        raise ValueError("direct_pdf_input_invalid")
    if EXTRA <= set(data["values"]):
        instruction, evidence = (
            data["values"][key] for key in ("gate_access_instruction", "gate_access_evidence_ref")
        )
        if (
            not isinstance(instruction, str)
            or not instruction.strip()
            or len(instruction) > 2048
            or not isinstance(evidence, str)
            or not 1 <= len(evidence) <= 256
            or any(ord(c) < 33 or ord(c) > 126 for c in evidence)
        ):
            raise ValueError("direct_pdf_gate_evidence_invalid")
    raw = render_access_guide(data["values"], data["language"])
    return {
        "media_type": "application/pdf",
        "filename": f"arrival-guide-{data['language']}.pdf",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "data_base64": base64.b64encode(raw).decode("ascii"),
    }
