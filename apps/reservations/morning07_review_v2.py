"""Recipient presentations of the existing campaign/three permanent review slots."""

from django.conf import settings
from django.utils import timezone

from . import morning07_resources_v2 as resources
from . import website_review_source_v2 as reviews
from .message_receipt_models import WebsiteMessageExpectation
from .message_relay_models import WebsiteMessageRelay
from .morning07_source_update import MARKER


def marked(slot):
    return slot.campaign.scenario == "07" and slot.basis.get("morning_source_version") == MARKER


def closed_or_unknown(slot):
    rows = WebsiteMessageExpectation.objects.filter(relay__scenario="07", relay__event_id=slot.pk)
    return any(
        r.state in {"sent", "delivered", "read", "accepted", "uncertain"}
        or r.source_binding.get("s07_attempt_history", {}).get("any_signed_sent")
        for r in rows
    )


def own_failed_binding_readable(slot, row):
    """READ only for the same proven failed binding; never reopen/register a slot.

    Root must still require explicit manager17 after any signed Sent and fresh
    Google/pause/confirmation policy before claim/POST. Other presentations,
    unknown outcomes and D/R keep the original campaign fence.
    """
    from .morning07_history_candidate import complete_known_failure

    rows = list(
        WebsiteMessageExpectation.objects.filter(relay__scenario="07", relay__event_id=slot.pk)
    )
    own = next((item for item in rows if item.relay_id == row.pk), None)
    return complete_known_failure(own) and not any(
        item.relay_id != row.pk
        and (
            item.state in {"sent", "delivered", "read", "accepted", "uncertain"}
            or item.source_binding.get("s07_attempt_history", {}).get("any_signed_sent")
            or item.attempts_claimed > 0
            and not complete_known_failure(item)
        )
        for item in rows
    )


def register(slot, stay):
    _, life = resources.basis(stay)
    epoch = life["recipient_epoch"]
    if not marked(slot) or timezone.now() >= slot.expires_at or closed_or_unknown(slot):
        return None
    row, created = WebsiteMessageRelay.objects.get_or_create(
        scenario="07",
        financial=False,
        event_id=slot.pk,
        message_type=f"review_followup_{slot.step}",
        recipient_epoch_id=epoch["event_id"],
        defaults={
            "stay_id": stay.pk,
            "revision": epoch["revision"],
            "job_sha256": reviews.source.sha(
                resources.presentation_key(slot.job_sha256, epoch["event_id"])
            ),
            "source_occurred_at": slot.campaign.source_occurred_at,
            "not_before": slot.not_before,
            "expires_at": slot.expires_at,
        },
    )
    from apps.notifications.direct_message_ownership import mark_new_relay

    mark_new_relay(row, "morning07", created=created)
    return row


def facts_for_row(row, *, render_source_event_id=None, prepared_at_epoch=None, direct_binding=None):
    stay = reviews.locked_stay("07", row.stay_id)
    slot = (
        reviews.WebsiteReviewSlot.objects.select_for_update()
        .select_related("campaign")
        .get(
            pk=row.event_id,
            campaign__stay_id=stay.pk,
            campaign__scenario="07",
            step=reviews.KINDS[row.message_type],
        )
    )
    event, life = resources.basis(stay)
    original = slot.basis["scope"]
    now = timezone.now()
    if (
        not marked(slot)
        or not (
            getattr(settings, "MESSAGE_REVIEW_SOURCE_V2_ENABLED", False) is True
            if direct_binding is not None
            else reviews.enabled()
        )
        or stay.status == "cancelled"
        or not reviews.payment_eligible(stay, "07")
        or now >= slot.expires_at
        or original["ends_at"] != stay.ends_at.isoformat()
        or original["listing_map_id"] != str(stay.property.hostaway_listing_map_id)
        or original["time_zone"] != stay.time_zone
    ):
        raise ValueError("s07_review_current_source_changed")
    schedule, end = reviews.schedule(stay.ends_at, stay.time_zone)
    if slot.not_before != schedule[slot.step - 1] or slot.expires_at != (
        schedule[slot.step] if slot.step < 3 else end
    ):
        raise ValueError("s07_review_original_schedule_changed")
    result = reviews.source.base_facts(
        stay, event, "07", row.job_sha256, row.message_type, direct=direct_binding is not None
    )
    result.update(
        available=True,
        source_family="lsa07_review",
        source_owner_family="website",
        source_event_id=str(slot.pk),
        source_event_key=f"website:07:review:{slot.pk}",
        source_occurred_at=slot.campaign.source_occurred_at.isoformat(),
        not_before=slot.not_before.isoformat(),
        expires_at=slot.expires_at.isoformat(),
        legacy_state=reviews.local_history(stay, "07"),
    )
    displayed = resources.bound(
        result,
        stay,
        resource_id=slot.pk,
        resource_revision=original["reservation_revision"],
        base_key=slot.job_sha256,
        kind=row.message_type,
        render_source_event_id=render_source_event_id,
        prepared_at_epoch=prepared_at_epoch,
        direct_binding=direct_binding,
    )
    if (
        result["job_sha256"] != row.job_sha256
        or result["reservation_revision"] != row.revision
        or result["recipient_epoch"]["event_id"] != str(row.recipient_epoch_id)
        or row.not_before != slot.not_before
        or row.expires_at != slot.expires_at
    ):
        raise ValueError("s07_review_presentation_mismatch")
    scope = reviews.scope(displayed, event, "07")
    result.update(
        review_scope=scope,
        domain_authorized=slot.not_before <= now
        and result["legacy_state"] == "not_attempted"
        and (
            direct_readable(slot, row)
            if direct_binding is not None
            else (not closed_or_unknown(slot) or own_failed_binding_readable(slot, row))
        )
        and result["consent"].get("revoked") is not True,
    )
    from .references import stay_number

    values = {
        "guest_name": displayed.guest_name,
        "listing_name": getattr(displayed.property, "name_" + displayed.guest_language, "")
        or displayed.property.name_en,
        "booking_reference": stay_number(displayed, "07"),
        "departure_date": stay.ends_at.astimezone(reviews.ZoneInfo(stay.time_zone))
        .date()
        .isoformat(),
    }
    result["template_context"] = {
        k: result[k]
        for k in (
            "scenario",
            "source_family",
            "job_sha256",
            "reservation_key",
            "reservation_revision",
            "recipient_ref",
            "source_event_key",
            "source_message_type",
            "purpose",
            "language",
            "not_before",
            "expires_at",
        )
    }
    result["template_context"].update(
        source_context_ref=reviews.TAG + ":" + row.job_sha256,
        recipient_binding_sha256=reviews.source.sha(
            result["reservation_key"] + ":" + result["recipient_e164"]
        ),
        preflight_status="ready",
        values=values,
        review_campaign_step=slot.step,
        resource_binding=result["resource_binding"],
        render_source_event_id=result["render_source_event_id"],
    )
    if direct_binding is None:
        from .message_receipts import projected_expectation

        result["receipt_expectation"] = projected_expectation(result)
    return event, reviews.source.scoped_facts(result)


def direct_readable(slot, row):
    # Existing Root-owned/campaign evidence is retained locally, never queried
    # through Root. A separate presentation cannot reopen a used campaign slot.
    if closed_or_unknown(slot):
        return False
    for sibling in WebsiteMessageRelay.objects.filter(scenario="07", event_id=slot.pk):
        value = sibling.direct_transport.get("result", {})
        if (
            sibling.pk != row.pk
            and value.get("total_attempts", 0)
            and (
                value.get("send_success") or value.get("state") not in {"known_failed", "exhausted"}
            )
        ):
            return False
        if sibling.pk == row.pk and (value.get("delivered") or value.get("read")):
            return False
    return True  # Canonical n8n attempt/manager/unknown rules remain mandatory.


def consume(expectation, slot):
    _, facts = facts_for_row(expectation.relay)
    epoch = facts["recipient_epoch"]["event_id"]
    presentations = slot.basis.setdefault("presentations", {})
    if (
        epoch in presentations
        or not facts["domain_authorized"]
        or expectation.attempts_claimed != 0
        or expectation.state != "prepared"
        or expectation.provider_message_id
        or expectation.wamid
        or any(
            expectation.identity.get(k) != facts.get(k)
            for k in (
                "job_sha256",
                "reservation_revision",
                "recipient_ref",
                "purpose",
                "source_event_key",
            )
        )
    ):
        raise ValueError("s07_review_slot_already_bound")
    presentations[epoch] = {
        "request_id": expectation.pk,
        "expectation_ref": str(expectation.expectation_ref),
    }
    expectation.source_binding.update(
        contract=reviews.TAG,
        slot_id=str(slot.pk),
        campaign_id=str(slot.campaign_id),
        step=slot.step,
        resource_binding=facts["resource_binding"],
    )
    expectation.save(update_fields=["source_binding"])
    if not slot.expectation_id:
        slot.expectation = expectation
    slot.save(update_fields=["basis", "expectation"])
