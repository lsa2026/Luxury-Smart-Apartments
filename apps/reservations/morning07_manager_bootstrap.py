"""Independent ACK0 for an explicitly admitted, pristine marked S07 manager job.

Evidence is fetched with Root's proof capability, never read from POST metadata.
No relay is created and no unknown or previous expectation is reopened.
"""

import re

from django.utils import timezone
from django.utils.dateparse import parse_datetime

FIELDS = {
    "contract_version",
    "admission_ref",
    "state",
    "scenario",
    "source_family",
    "job_sha256",
    "request_id",
    "binding_ref",
    "reservation_key",
    "dispatch_revision",
    "recipient_ref",
    "recipient_generation",
    "semantic_key",
    "authorized_at",
    "expires_at",
    "source_evidence_ref",
    "dispatch_allowed",
}


def begin(row, proof, view):
    from .message_receipt_models import WebsiteMessageExpectation
    from .models import MorningStay
    from .morning07_core_v2 import owns

    if not isinstance(view, dict) or "manager_retry_admission" not in view:
        return None
    meta = view["manager_retry_admission"]
    now = timezone.now()
    family = (
        "lsa07_review"
        if row.message_type.startswith("review_followup_")
        else "lsa07_payment_link"
        if row.message_type == "payment_link"
        else "lsa07_payment"
        if row.financial
        else "lsa07"
    )
    if (
        row.scenario != "07"
        or row.recipient_epoch_id is None
        or row.state not in {"pending", "held", "forwarding"}
        or not owns(MorningStay.objects.get(pk=row.stay_id))
        or WebsiteMessageExpectation.objects.filter(relay=row).exists()
        or not isinstance(meta, dict)
        or set(meta) != FIELDS
        or meta.get("contract_version") != "yc20-manager-message-retry-source-1"
        or meta.get("state") != "ready"
        or meta.get("scenario") != "07"
        or meta.get("dispatch_allowed") is not False
        or proof.get("proof_stage") != "intake_held"
        or proof.get("state") not in {"held", "prepared"}
        or meta.get("source_family") != family
        or type(proof.get("attempts_claimed")) is not int
        or proof["attempts_claimed"] != 0
        or proof.get("provider_attempted") is not False
        or proof.get("provider_message_id") is not None
        or proof.get("wamid") is not None
        or row.request_id not in {"", proof["request_id"]}
        or type(meta.get("recipient_generation")) is not int
        or meta["recipient_generation"] < 1
        or not isinstance(meta.get("source_evidence_ref"), str)
        or not 1 <= len(meta["source_evidence_ref"]) <= 512
        or any(
            not isinstance(meta.get(k), str) or not re.fullmatch(r"[a-f0-9]{64}", meta[k])
            for k in ("admission_ref", "job_sha256", "semantic_key")
        )
        or any(
            meta.get(k) != proof.get(k)
            for k in (
                "source_family",
                "job_sha256",
                "request_id",
                "binding_ref",
                "reservation_key",
                "recipient_ref",
            )
        )
        or meta.get("dispatch_revision") != proof.get("reservation_revision")
    ):
        raise ValueError("s07_manager_pristine_admission_required")
    authorized, expires = parse_datetime(meta["authorized_at"]), parse_datetime(meta["expires_at"])
    if (
        not authorized
        or not expires
        or not timezone.is_aware(authorized)
        or not timezone.is_aware(expires)
        or not authorized <= now < expires
    ):
        raise ValueError("s07_manager_admission_expired")
    prior = row.state
    # Existing Source financial/Registry checks require a forwarding journal.
    # The surrounding source transaction restores this on any failure.
    row.state = "forwarding"
    row.save(update_fields=["state"])
    return {"prior_state": prior, "admission": dict(meta)}


def validate(session, facts):
    if session is None:
        return
    meta = session["admission"]
    if (
        facts.get("morning_source_version") != "unified-morning-2"
        or facts.get("current_source_verified") is not True
        or facts.get("domain_authorized") is not True
        or meta["semantic_key"] != facts.get("semantic_key")
        or meta["dispatch_revision"] != facts.get("reservation_revision")
        or any(meta[k] != facts.get(k) for k in ("job_sha256", "reservation_key", "recipient_ref"))
    ):
        raise ValueError("s07_manager_current_source_changed")


def restore(row, session):
    if session is not None:
        row.state = session["prior_state"]
        row.save(update_fields=["state"])


def finish(row, expectation, session):
    if session is None:
        return
    expectation.source_binding["s07_manager_bootstrap"] = {
        "contract_version": "site01-morning07-manager-bootstrap-1",
        "prior_state": session["prior_state"],
        "admission": session["admission"],
    }
    expectation.save(update_fields=["source_binding"])
    # This records verified Root binding/prepare only, never guest acceptance.
    row.state, row.request_id, row.reason = "accepted", expectation.request_id, "manager_ack_bound"
    row.save(update_fields=["state", "request_id", "reason", "updated_at"])
