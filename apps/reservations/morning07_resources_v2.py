"""Original S07 resources with explicit source-owned recipient presentations."""

import json
from copy import copy
from uuid import uuid5

from . import message_source_authorization as source
from . import morning07_lifecycle_candidate as lifecycle
from .morning07_core_v2 import owns
from .morning07_source_update import MARKER, lineage, source_snapshot

VERSION = "site01-morning07-resource-binding-2"


def basis(stay):
    event = stay.latest_communication_event()
    if not event or not source.current_core(stay, event, source.SOURCES["07"][4]):
        raise ValueError("s07_resource_current_source_required")
    value = lineage(event)
    if not value:
        raise ValueError("s07_resource_lineage_required")
    return event, value


def presentation_key(base_key, epoch_id):
    return f"{base_key}:recipient:{epoch_id}"


def link_id(stay):
    return uuid5(stay.pk, "morning07-link-resource-v2")


def financial_fingerprint(stay):
    material = {
        "version": "morning07-financial-2",
        "property_id": str(stay.property_id),
        "environment": stay.environment,
        "amount_sar": f"{stay.amount_sar:.2f}",
        "currency": "SAR",
    }
    material.update(
        {k: getattr(stay, k).isoformat() for k in ("starts_at", "ends_at", "expires_at")}
    )
    return source.sha(json.dumps(material, sort_keys=True, separators=(",", ":")))


def collection_fingerprint(facts):
    return source.sha(
        json.dumps(
            {
                k: facts[k]
                for k in (
                    "hostaway_reservation_id",
                    "listing_map_id",
                    "proof_kind",
                    "proof_key",
                    "amount_sar",
                    "currency",
                    "paid_at",
                    "starts_at",
                    "ends_at",
                    "timezone",
                )
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def bound(
    result,
    stay,
    *,
    resource_id,
    resource_revision,
    base_key,
    kind,
    fingerprint="",
    render_source_event_id=None,
    prepared_at_epoch=None,
    direct_binding=None,
):
    from .message_receipt_models import WebsiteMessageExpectation

    event, life = basis(stay)
    epoch = life["recipient_epoch"]
    locator = source.sha(presentation_key(base_key, epoch["event_id"]))
    prior = (
        None
        if direct_binding is not None
        else WebsiteMessageExpectation.objects.filter(
            relay__scenario="07", relay__stay_id=stay.pk, relay__job_sha256=locator
        ).first()
    )
    if direct_binding is not None:
        render_source_event_id = direct_binding.get("render_source_event_id")
        prepared_at_epoch = direct_binding.get("render_at_epoch")
    pin = prior.source_binding.get("render_source_event_id") if prior else render_source_event_id
    if prior and (
        prior.source_binding.get("morning_source_version") != MARKER
        or not pin
        or render_source_event_id is not None
        and str(render_source_event_id) != pin
    ):
        raise ValueError("s07_resource_bound_snapshot_mismatch")
    retained = lifecycle.personal_render_snapshot(
        event,
        life,
        pinned_event_id=pin,
        prepared_at_epoch=prior.prepared_at_epoch if prior else prepared_at_epoch,
    )
    snapshot = stay.communication_events.get(pk=retained["source_event"]["event_id"])
    resource = {
        "contract_version": VERSION,
        "resource_kind": kind,
        "resource_id": str(resource_id),
        "resource_revision": str(resource_revision),
        "financial_fingerprint": fingerprint,
        "recipient_epoch": dict(epoch),
    }
    result.update(
        morning_source_version=MARKER,
        source_snapshot=source_snapshot(event),
        resource_binding=resource,
        latest_data_event_id=str(event.pk),
        latest_data_revision=str(event.revision),
        recipient_epoch=dict(epoch),
        render_source_event_id=str(snapshot.pk),
        reservation_revision=epoch["revision"],
        job_sha256=locator,
        semantic_key=source.sha(
            json.dumps(
                [
                    "site01-morning07-resource-slot-2",
                    result["reservation_key"],
                    result["purpose"],
                    str(resource_id),
                    epoch["event_id"],
                ],
                separators=(",", ":"),
            )
        ),
        semantic_key_version="site01-morning07-resource-slot-2",
        language=retained["language"],
        source_independent_message_eligible=True,
    )
    displayed = copy(stay)
    displayed._display_payload = snapshot.payload
    displayed.guest_name = snapshot.payload["guest_name"]
    displayed.guest_language = snapshot.payload["guest_language"]
    return displayed


def register_financial(stay):
    """Called by new marked capture only; existing resource UUIDs never migrate."""

    from . import morning07_payments as payments
    from .message_relay_models import WebsiteMessageRelay
    from .message_source_relay import producer_enabled as enabled
    from .models import MorningPaymentLinkDelivery

    if not owns(stay) or stay.status == "cancelled" or not enabled():
        return
    event, life = basis(stay)
    epoch = life["recipient_epoch"]
    if not stay.paid_at:
        resource, _ = MorningPaymentLinkDelivery.objects.get_or_create(
            pk=link_id(stay),
            defaults={
                "stay": stay,
                "fingerprint": financial_fingerprint(stay),
                "state": "queued",
            },
        )
        kind, financial, base = (
            "payment_link",
            False,
            "morning-pay-" + str(resource.pk),
        )
        at = resource.created_at
    else:
        resource = (
            stay.payment_events.filter(payload__morning_source_version=MARKER)
            .order_by("payment_revision")
            .first()
        )
        if resource is None:
            return
        kind, financial, base = (
            "payment_success",
            True,
            payments.reference(resource.pk, "payment_success")[0],
        )
        at = stay.paid_at
    row, created = WebsiteMessageRelay.objects.get_or_create(
        scenario="07",
        financial=financial,
        event_id=resource.pk,
        message_type=kind,
        recipient_epoch_id=epoch["event_id"],
        defaults={
            "stay_id": stay.pk,
            "revision": epoch["revision"],
            "job_sha256": source.sha(presentation_key(base, epoch["event_id"])),
            "source_occurred_at": at,
            "not_before": resource.created_at,
            "expires_at": payments.notice_expires_at(resource) if financial else stay.ends_at,
        },
    )
    from apps.notifications.direct_message_ownership import mark_new_relay

    mark_new_relay(row, "morning07", created=created)
    if created and kind in {"payment_link", "payment_success"}:
        from .morning_immediate_payment import wake_after_commit

        wake_after_commit(row)


def render_facts(row, *, render_source_event_id, prepared_at_epoch):
    from . import website_financial_source_v2 as financial

    if row.message_type == "payment_link":
        return financial.payment_link_source(
            row.event_id,
            "07",
            render_source_event_id=render_source_event_id,
            prepared_at_epoch=prepared_at_epoch,
        )
    if row.message_type == "payment_success":
        return financial.payment_confirmation_source(
            row.event_id,
            "07",
            render_source_event_id=render_source_event_id,
            prepared_at_epoch=prepared_at_epoch,
        )
    if row.message_type.startswith("review_followup_"):
        from .morning07_review_v2 import facts_for_row

        return facts_for_row(
            row, render_source_event_id=render_source_event_id, prepared_at_epoch=prepared_at_epoch
        )[1]
    if row.message_type == "reminder_checkout":
        return checkout_facts(
            row.stay_id,
            row.job_sha256,
            render_source_event_id=render_source_event_id,
            prepared_at_epoch=prepared_at_epoch,
        )
    return None


def checkout_facts(
    stay_id, locator, *, render_source_event_id=None, prepared_at_epoch=None, direct_binding=None
):
    from datetime import timedelta

    from django.utils import timezone

    from .message_receipts import projected_expectation
    from .models import MorningStay
    from .website_financial_source_v2 import variables

    stay = MorningStay.objects.select_related("property").get(pk=stay_id)
    event, life = basis(stay)
    if stay.status == "cancelled" or stay.ends_at <= timezone.now():
        return None
    original, window = None, None
    for candidate in stay.communication_events.order_by("revision"):
        next_window = (candidate.payload["starts_at"], candidate.payload["ends_at"])
        if next_window != window:
            original, window = candidate, next_window
    base = (
        f"lsa07:{stay.pk}:checkout:{stay.property.hostaway_listing_map_id}:"
        f"{int(stay.ends_at.timestamp() * 1000)}"
    )
    due = stay.ends_at - timedelta(hours=1)
    if original.created_at > due:
        return None
    result = source.base_facts(
        stay, original, "07", locator, "reminder_checkout", direct=direct_binding is not None
    )
    result.update(
        source_event_key=f"website:07:core:{original.pk}",
        source_occurred_at=original.created_at.isoformat(),
        not_before=due.isoformat(),
        legacy_state="not_attempted",
    )
    displayed = bound(
        result,
        stay,
        resource_id=original.pk,
        resource_revision=original.revision,
        base_key=base,
        kind="reminder_checkout",
        render_source_event_id=render_source_event_id,
        prepared_at_epoch=prepared_at_epoch,
        direct_binding=direct_binding,
    )
    if result["job_sha256"] != locator:
        return None
    result.update(
        domain_authorized=result["consent"].get("revoked") is not True,
        variables=variables(displayed, "07"),
    )
    if direct_binding is None:
        result["receipt_expectation"] = projected_expectation(result)
    return source.scoped_facts(result)


def register_checkout(stay):
    from datetime import timedelta

    from .message_relay_models import WebsiteMessageRelay
    from .message_source_relay import producer_enabled as enabled

    if not enabled():
        return None
    event, life = basis(stay)
    original, window = event, None
    for candidate in stay.communication_events.order_by("revision"):
        next_window = (candidate.payload["starts_at"], candidate.payload["ends_at"])
        if next_window != window:
            original, window = candidate, next_window
    base = (
        f"lsa07:{stay.pk}:checkout:{stay.property.hostaway_listing_map_id}:"
        f"{int(stay.ends_at.timestamp() * 1000)}"
    )
    epoch = life["recipient_epoch"]
    if stay.status == "cancelled" or original.created_at > stay.ends_at - timedelta(hours=1):
        return None
    row, created = WebsiteMessageRelay.objects.get_or_create(
        scenario="07",
        financial=False,
        event_id=original.pk,
        message_type="reminder_checkout",
        recipient_epoch_id=epoch["event_id"],
        defaults={
            "stay_id": stay.pk,
            "revision": epoch["revision"],
            "job_sha256": source.sha(presentation_key(base, epoch["event_id"])),
            "source_occurred_at": original.created_at,
            "not_before": stay.ends_at - timedelta(hours=1),
            "expires_at": stay.ends_at,
        },
    )
    from apps.notifications.direct_message_ownership import mark_new_relay

    mark_new_relay(row, "morning07", created=created)
    return row
