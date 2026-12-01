"""Signed status chronology, additive to the existing private invoice proof."""

from django.core.exceptions import ValidationError
from django.utils import timezone

EXTRA = {"send_success", "status_timestamps", "failure_evidence_ref"}
STATUSES = {"sent", "delivered", "read", "failed"}


def selected(times):
    if times["read"] is not None:
        return "read"
    if times["delivered"] is not None:
        return "delivered"
    sent, failed = times["sent"], times["failed"]
    if failed is not None and (sent is None or failed >= sent):
        return "rejected"
    return "sent" if sent is not None else None


def merge(row, proof):
    present = EXTRA.intersection(proof)
    if not present:
        return None  # Existing v1 proofs keep their established verifier.
    times = proof.get("status_timestamps")
    if (
        present != EXTRA
        or not isinstance(times, dict)
        or set(times) != STATUSES
        or type(proof["send_success"]) is not bool
    ):
        raise ValidationError("Invoice signed history required")
    lower = int(row.created_at.timestamp()) - 5
    upper = int(timezone.now().timestamp()) + 5
    if any(
        t is not None and (type(t) is not int or not lower <= t <= upper) for t in times.values()
    ):
        raise ValidationError("Invoice signed history time invalid")
    success = any(times[s] is not None for s in ("sent", "delivered", "read"))
    failure = times["failed"] is not None
    ref = proof["failure_evidence_ref"]
    if (
        proof["send_success"] != success
        or proof["failure_observed"] != failure
        or (
            failure
            and (
                not isinstance(ref, str)
                or not 1 <= len(ref) <= 255
                or not ref.startswith("sma19-invoice:")
            )
        )
        or (not failure and ref is not None)
        or (any(t is not None for t in times.values()) and proof["attempts_claimed"] != 1)
    ):
        raise ValidationError("Invoice signed history inconsistent")
    canonical = selected(times)
    if canonical is not None and proof["state"] != canonical:
        raise ValidationError("Invoice current signed state mismatch")
    if canonical is None and proof["state"] in {"sent", "delivered", "read"}:
        raise ValidationError("Invoice signed success evidence missing")
    previous = row.receipt_history or {}
    saved = previous.get("status_timestamps", {s: None for s in STATUSES})
    if not previous and row.observed_at:
        # Retain a status already verified under legacy v1, without inventing
        # sent from API acceptance or inferring a send from a payment record.
        if row.provider_state in {"sent", "delivered", "read"}:
            saved[row.provider_state] = int(row.observed_at.timestamp())
        elif row.provider_state == "rejected" and row.failure_observed:
            saved["failed"] = int(row.observed_at.timestamp())
    combined = {
        s: max(t for t in (saved.get(s), times[s]) if t is not None)
        if saved.get(s) is not None or times[s] is not None
        else None
        for s in STATUSES
    }
    failed_ref = previous.get("failure_evidence_ref") or row.failure_evidence_ref or None
    if failure and (saved.get("failed") is None or times["failed"] >= saved["failed"]):
        failed_ref = ref
    return {
        "send_success": any(combined[s] is not None for s in ("sent", "delivered", "read")),
        "status_timestamps": combined,
        "failure_evidence_ref": failed_ref,
    }, selected(combined)
