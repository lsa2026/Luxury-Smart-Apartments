"""Authenticated n8n status projection on existing Site rows; never sends."""

from datetime import UTC, datetime

from django.db import transaction

from . import direct_message_ownership as owner
from .direct_message_result import merge, observations


def _store(envelope, result, business_id):
    value = merge(envelope.get("result"), result, business_id)
    if envelope.get("request_id") not in {None, value["request_id"]} or envelope.get(
        "content_sha256"
    ) not in {None, value["content_sha256"]}:
        raise ValueError("direct_prepared_binding_changed")
    envelope.update(
        request_id=value["request_id"], content_sha256=value["content_sha256"], result=value
    )
    envelope.pop("source_wait", None)
    return value


def _times(value):
    return {
        state: max(
            (
                o["observed_at_epoch"]
                for o in observations(value["history"])
                if o["status"] == state
            ),
            default=None,
        )
        for state in ("sent", "delivered", "read", "failed")
    }


def _selected_provider(value):
    history = value["history"]
    if not history:
        return ""
    successes = [
        (o["observed_at_epoch"], p["ordinal"], p["provider_id"])
        for p in history
        for o in p["observations"]
        if o["status"] in {"sent", "delivered", "read"}
    ]
    return max(successes)[2] if successes else history[-1]["provider_id"] or ""


@transaction.atomic
def record_relay(result):
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    row = WebsiteMessageRelay.objects.select_for_update().get(pk=result["business_id"])
    if (
        not owner.owns(row)
        or row.message_type == "source_update"
        or len(result.get("request_id", "")) > 128
    ):
        raise ValueError("direct_result_owner_mismatch")
    value = _store(row.direct_transport, result, str(row.pk))
    if row.request_id not in {"", value["request_id"]}:
        raise ValueError("direct_request_id_changed")
    row.request_id = value["request_id"]
    row.state = "accepted"  # durable n8n registration, not guest success
    row.reason = "direct_" + value["state"]
    row.save(update_fields=["direct_transport", "request_id", "state", "reason", "updated_at"])
    if row.payment_request_delivery_id:
        from apps.payments.models import PaymentRequestDelivery

        delivery = PaymentRequestDelivery.objects.select_for_update().get(
            pk=row.payment_request_delivery_id
        )
        delivery.status = {
            "known_failed": "failed",
            "exhausted": "failed",
            "unknown": "uncertain",
            "blocked": "held",
            "queued": "ycloud",
            "sending": "ycloud",
        }.get(value["state"], value["state"])
        delivery.provider_message_id = _selected_provider(value)
        if len(delivery.provider_message_id) > 255:
            raise ValueError("direct_provider_id_invalid")
        times = _times(value)
        success_at = [times[k] for k in ("sent", "delivered", "read") if times[k] is not None]
        if success_at and not delivery.sent_at:
            delivery.sent_at = datetime.fromtimestamp(min(success_at), UTC)
        delivery.error_code = value["provider_code"] or ""
        delivery.save(update_fields=["status", "provider_message_id", "sent_at", "error_code"])
    if row.scenario == "07" and row.message_type == "loyalty_invitation":
        from apps.reservations.morning07_booking_invitation import project_direct_receipt

        project_direct_receipt(row, value, _selected_provider(value))
    return value


@transaction.atomic
def record_manual(result):
    from apps.notifications import manual_guest_source as source
    from apps.notifications.models import ManualGuestMessage

    row = ManualGuestMessage.objects.select_for_update().get(pk=result["business_id"])
    if not owner.owns(row, "guest_manual") or source.delivery_channel(row) != "whatsapp":
        raise ValueError("direct_result_owner_mismatch")
    if not row.confirmed_at or row.preview.get("content_digest") != result.get("content_sha256"):
        raise ValueError("direct_manual_preview_mismatch")
    value = _store(row.receipt["direct_transport"], result, str(row.pk))
    times = _times(value)
    row.receipt.update(
        send_success=value["send_success"],
        status_timestamps=times,
        failure_observed=times["failed"] is not None,
        provider_message_id=_selected_provider(value),
        receipt_evidence_ref=value["evidence_ref"],
    )
    row.status = {"known_failed": "failed", "exhausted": "failed", "blocked": "rejected"}.get(
        value["state"], value["state"]
    )
    row.error_code = value["provider_code"] or ""
    row.save(update_fields=["receipt", "status", "error_code", "updated_at"])
    return value
