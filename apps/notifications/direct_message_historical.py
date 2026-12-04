"""Correlate and import old receipts without adopting their dispatch owner."""

import copy
from uuid import UUID

from django.db import transaction

from . import direct_message_ownership as owner
from .direct_message_receipts import _selected_provider, _times
from .direct_message_result import merge

IDENTITY = "site01-direct-historical-identity-1"
RESULT = "yc20-direct-historical-result-1"
STORE = "n8n_historical"


def matches_source(row, source):
    return (
        source == "payment_request"
        and row.scenario == "01"
        or source == "extension_checkout"
        and row.scenario == "02"
        or source == "morning07"
        and row.scenario == "07"
    ) and row.message_type != "source_update"


def website_identity(expectation):
    row, identity = expectation.relay, expectation.identity
    if (
        owner.has_binding(row)
        or identity.get("request_id") != expectation.request_id
        or identity.get("job_sha256") != row.job_sha256
        or identity.get("scenario") != row.scenario
        or row.request_id not in {"", expectation.request_id}
    ):
        raise ValueError("historical_binding_mismatch")
    return {
        "kind": "website",
        "request_id": expectation.request_id,
        "binding_ref": identity["binding_ref"],
        "job_sha256": row.job_sha256,
        "expectation_ref": str(expectation.expectation_ref),
        "prepare_ref": expectation.prepare_ref,
        "content_sha256": identity["content_digest"],
    }


def manual_identity(row):
    from .manual_guest_source import delivery_channel

    if owner.has_binding(row) or delivery_channel(row) != "whatsapp":
        raise ValueError("historical_binding_mismatch")
    if not row.confirmed_at or not row.preview:
        raise LookupError("historical_identity_not_found")
    return {
        "kind": "manual",
        "request_id": str(row.pk),
        "content_sha256": row.preview["content_digest"],
        "preview_ref": row.preview["preview_ref"],
    }


def identity(source, business_id):
    if source == "guest_manual":
        from .models import ManualGuestMessage

        row = ManualGuestMessage.objects.get(pk=business_id)
        value = manual_identity(row)
    else:
        from apps.reservations.message_receipt_models import WebsiteMessageExpectation

        prior = WebsiteMessageExpectation.objects.select_related("relay").get(relay_id=business_id)
        if not matches_source(prior.relay, source):
            raise ValueError("historical_source_mismatch")
        value = website_identity(prior)
    return {"contract_version": IDENTITY, "source": source, "identity": value}


def refresh(source, business_id):
    from .direct_message_client import call

    before = identity(source, business_id)
    packet = call(source, business_id, "status")
    if packet.get("source") != source or packet.get("identity") != before["identity"]:
        raise ValueError("historical_binding_mismatch")
    return record(packet, manual=source == "guest_manual")


def _merge(previous, packet, business_id, expected):
    result = packet["result"]
    if (
        not isinstance(result, dict)
        or result.get("business_id") is not None
        or result.get("next_action_at") is not None
        or result.get("request_id") != expected["request_id"]
        or result.get("content_sha256") != expected["content_sha256"]
    ):
        raise ValueError("historical_result_mismatch")
    result = {**result, "business_id": str(business_id)}
    return merge(previous, result, business_id, historical=True)


def _state(value):
    return {
        "queued": "prepared",
        "sending": "uncertain",
        "known_failed": "failed",
        "exhausted": "failed",
        "unknown": "uncertain",
        "blocked": "held",
    }.get(value["state"], value["state"])


@transaction.atomic
def record(packet, *, manual=False):
    if (
        not isinstance(packet, dict)
        or set(packet) != {"contract_version", "source", "identity", "result"}
        or packet["contract_version"] != RESULT
        or not isinstance(packet["identity"], dict)
    ):
        raise ValueError("historical_result_invalid")
    if manual:
        from .models import ManualGuestMessage

        if packet["source"] != "guest_manual":
            raise ValueError("historical_source_mismatch")
        row = ManualGuestMessage.objects.select_for_update().get(
            pk=UUID(packet["identity"]["request_id"])
        )
        expected = manual_identity(row)
        if expected != packet["identity"]:
            raise ValueError("historical_binding_mismatch")
        value = _merge(row.receipt.get(STORE), packet, row.pk, expected)
        times = _times(value)
        old_times = row.receipt.get("status_timestamps", {})
        # Never discard evidence already saved by the old receipt importer.
        times = {
            k: max((v for v in (times[k], old_times.get(k)) if v is not None), default=None)
            for k in times
        }
        from .invoice_receipt_history import selected

        row.receipt.update(
            **{STORE: value},
            status_timestamps=times,
            send_success=bool(row.receipt.get("send_success")) or value["send_success"],
            failure_observed=bool(row.receipt.get("failure_observed"))
            or times["failed"] is not None,
        )
        row.status = selected(times) or {
            "known_failed": "failed",
            "exhausted": "failed",
            "blocked": "rejected",
        }.get(value["state"], value["state"])
        row.save(update_fields=["receipt", "status", "updated_at"])
        return str(row.pk)

    from apps.reservations.message_receipt_models import WebsiteMessageExpectation

    prior = (
        WebsiteMessageExpectation.objects.select_for_update()
        .select_related("relay")
        .get(expectation_ref=UUID(packet["identity"]["expectation_ref"]))
    )
    row = prior.relay
    if not matches_source(row, packet["source"]):
        raise ValueError("historical_source_mismatch")
    expected = website_identity(prior)
    if expected != packet["identity"]:
        raise ValueError("historical_binding_mismatch")
    value = _merge(prior.source_binding.get(STORE), packet, row.pk, expected)
    provider_ids = {p["provider_id"] for p in value["history"] if p["provider_id"]}
    wamids = {p["wamid"] for p in value["history"] if p["wamid"]}
    if (
        prior.provider_message_id
        and prior.provider_message_id not in provider_ids
        or prior.wamid
        and prior.wamid not in wamids
    ):
        raise ValueError("historical_physical_evidence_missing")
    prior.source_binding = {**prior.source_binding, STORE: copy.deepcopy(value)}
    if prior.state != "read" and not (prior.state == "delivered" and not value["read"]):
        prior.state = _state(value)
    prior.attempts_claimed = max(prior.attempts_claimed, value["total_attempts"])
    # The old columns identify its original physical; child history stays JSON.
    if not prior.provider_message_id:
        prior.provider_message_id = _selected_provider(value)
    latest = max(
        (o for p in value["history"] for o in p["observations"]),
        key=lambda o: (o["observed_at_epoch"], o["status"] == "failed"),
        default=None,
    )
    if latest:
        prior.observed_at_epoch = max(prior.observed_at_epoch or 0, latest["observed_at_epoch"])
        prior.receipt_evidence_ref = value["evidence_ref"] or prior.receipt_evidence_ref
    prior.save(
        update_fields=[
            "source_binding",
            "state",
            "attempts_claimed",
            "provider_message_id",
            "observed_at_epoch",
            "receipt_evidence_ref",
        ]
    )
    # No legacy projector: those also queue wakes/alerts. Only delivery display
    # is updated here; financial, campaign and invitation resources are intact.
    if row.payment_request_delivery_id:
        from apps.payments.models import PaymentRequestDelivery

        delivery = PaymentRequestDelivery.objects.select_for_update().get(
            pk=row.payment_request_delivery_id
        )
        if delivery.status != "read" and not (delivery.status == "delivered" and not value["read"]):
            delivery.status = _state(value)
        delivery.save(update_fields=["status"])
    return str(row.pk)
