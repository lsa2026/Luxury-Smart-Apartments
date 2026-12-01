"""One authenticated, ephemeral ACK0 read; current Site authority stays independent."""

import json
from hashlib import sha256

from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from . import website_attempts
from .message_receipt_models import WebsiteMessageExpectation
from .message_relay_models import WebsiteMessageRelay

CONTRACT = "yc19-website-initial-validation-1"
FIELDS = {
    "contract_version",
    "proof",
    "prepared_content",
    "render_source",
    "physical_history",
    "expires_at_epoch",
}


class Invalid(ValueError):
    """A safe stage code, never a response body or capability."""


def candidate(request_id, binding_ref):
    # Selection is only a routing hint. Root still authenticates the capability,
    # and the normal Site verifier checks every identity and current money fact.
    if WebsiteMessageExpectation.objects.filter(request_id=request_id).exists():
        return False
    rows = WebsiteMessageRelay.objects.filter(
        scenario="01",
        payment_request_delivery__isnull=False,
        state="forwarding",
        request_id="",
    )
    # Root's existing binding_ref = canonical digest([caller, family, job]).
    # RID is a different composite digest; it must never be treated as jobSHA.
    for row in rows.iterator(chunk_size=100):
        expected = sha256(
            json.dumps(
                ["n8n20", "lsa01_payment_request", row.job_sha256],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if constant_time_compare(expected, binding_ref):
            return website_attempts.selected(row, initial=True)
    return False


@sensitive_variables()
def load(request_id, binding_ref, capability):
    from . import message_receipts as receipts

    try:
        value = receipts.fetch(request_id, capability, initial_validation=True)
    except Exception as exc:
        raise Invalid("ack0_bundle_read") from exc
    if not isinstance(value, dict) or set(value) != FIELDS or value["contract_version"] != CONTRACT:
        raise Invalid("ack0_bundle_schema")
    now = int(timezone.now().timestamp())
    expires = value["expires_at_epoch"]
    if type(expires) is not int or not now < expires <= now + 90:
        raise Invalid("ack0_bundle_expired")
    proof, content, render, history = (
        value[key] for key in ("proof", "prepared_content", "render_source", "physical_history")
    )
    if not all(isinstance(item, dict) for item in (proof, content, render, history)):
        raise Invalid("ack0_bundle_schema")
    if (
        set(proof) != receipts.PROOF_FIELDS
        or proof.get("request_id") != request_id
        or proof.get("binding_ref") != binding_ref
        or proof.get("source_family") != "lsa01_payment_request"
        or proof.get("scenario") != "01"
        or proof.get("transport") != "ycloud"
        or any(item.get("request_id") != request_id for item in (content, render, history))
        or any(item.get("prepare_ref") != proof.get("prepare_ref") for item in (content, render))
        or any(
            item.get("prepared_at_epoch") != proof.get("prepared_at_epoch")
            for item in (content, render)
        )
        or content.get("content_digest") != proof.get("content_digest")
        or history.get("contract_version") != "yc19-website-receipt-history-1"
        or type(history.get("attempts_claimed")) is not int
        or history["attempts_claimed"] != 0
        or history.get("proofs") != []
        or history.get("next_after_ordinal") is not None
        or any(
            item.get("dispatch_allowed") is not False for item in (proof, content, render, history)
        )
    ):
        raise Invalid("ack0_bundle_identity")
    # Full proof/content/render and canonical history validation remains in the
    # existing independent verifier, in the same transaction as READ issuance.
    return value
