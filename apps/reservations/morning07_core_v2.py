"""S07 core source selected only by a default-closed durable creation claim."""

from copy import copy

from django.utils import timezone

from . import message_source_authorization as source
from . import morning07_communications as comms
from . import morning07_lifecycle_candidate as lifecycle
from .morning07_source_update import MARKER, lineage, source_snapshot

SLOTS = {
    "status_new": "recipient_epoch",
    "house_rules": "recipient_epoch",
    "checkin_guide": "recipient_epoch",
    "status_modified": "dispatch_event",
    "status_cancelled": "dispatch_event",
    "loyalty_invitation": "booking_created",
}


def owns(stay):
    """Durable cohort fence, independent of dispatch pause/current cancellation."""
    first = stay.communication_events.filter(revision=1).first()
    return bool(first and first.payload.get("morning_source_version") == MARKER)


def key(stay_id, kind, slot_id):
    if kind not in SLOTS:
        raise ValueError("s07_core_kind_not_frozen")
    return f"lsa07:{stay_id}:v2:{kind}:{slot_id}"


def current(stay):
    event = stay.communication_events.filter(revision=stay.communication_revision).first()
    if (
        event is None
        or stay.environment != "production"
        or stay.ends_at <= timezone.now()
        or not comms.admitted(stay)
        or not source.current_core(stay, event, comms)
    ):
        return None
    basis = lineage(event)
    return (event, basis) if basis else None


def identity(stay, event, basis, kind):
    ref = basis[SLOTS[kind]]
    slot = stay.communication_events.get(pk=ref["event_id"])
    if (
        kind in {"status_modified", "status_cancelled"}
        and kind not in lineage(slot)["proposed_message_types"]
    ):
        return None
    semantic = lifecycle.message_slot(event, basis, source.PURPOSES[kind])
    return slot, {
        "job_sha256": source.sha(key(stay.pk, kind, slot.pk)),
        "source_event_key": f"website:07:core:{slot.pk}",
        "source_occurred_at": slot.created_at.isoformat(),
        "reservation_revision": str(slot.revision),
        **semantic,
    }


def facts(
    stay, locator, *, render_source_event_id=None, prepared_at_epoch=None, direct_binding=None
):
    pair = current(stay)
    if not pair:
        return None
    event, basis = pair
    selected = None
    for kind in SLOTS:
        if (stay.status == "cancelled") != (kind == "status_cancelled"):
            continue
        candidate = identity(stay, event, basis, kind)
        if candidate and candidate[1]["job_sha256"] == locator:
            selected = kind, *candidate
            break
    if selected is None:
        return None
    kind, slot, binding = selected
    from .message_receipt_models import WebsiteMessageExpectation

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
    if prior and (
        prior.source_binding.get("morning_source_version") != MARKER
        or not prior.source_binding.get("render_source_event_id")
    ):
        return None
    pinned = prior.source_binding.get("render_source_event_id") if prior else render_source_event_id
    if prior and render_source_event_id is not None and pinned != str(render_source_event_id):
        return None
    retained = lifecycle.personal_render_snapshot(
        event,
        basis,
        pinned_event_id=pinned,
        prepared_at_epoch=prior.prepared_at_epoch if prior else prepared_at_epoch,
    )
    snapshot = stay.communication_events.get(pk=retained["source_event"]["event_id"])
    result = source.base_facts(stay, slot, "07", locator, kind, direct=direct_binding is not None)
    result.update(
        **binding,
        morning_source_version=MARKER,
        latest_data_event_id=str(event.pk),
        latest_data_revision=str(event.revision),
        source_snapshot=source_snapshot(event),
        recipient_epoch=dict(basis["recipient_epoch"]),
        morning_lifecycle=basis,
        render_source_event_id=str(snapshot.pk),
        language=retained["language"],
        not_before=slot.created_at.isoformat(),
        domain_authorized=result["consent"]["revoked"] is not True,
        # Own-message history only. Other messages never prove this one succeeded.
        legacy_state="unknown"
        if direct_binding is not None
        else source.legacy_state(
            list(
                WebsiteMessageExpectation.objects.filter(
                    relay__job_sha256=locator, attempts_claimed__gt=0
                ).values_list("state", flat=True)
            )
        ),
        blockers=["core_template_and_access_data_owned_by_20"],
        trusted_render_variables={
            k: snapshot.payload.get(k)
            for k in (
                "guest_name",
                "guest_language",
                "listing_name",
                "listing_map_id",
                "starts_at",
                "ends_at",
                "timezone",
                "arrival_date",
                "departure_date",
                "check_in_time",
                "check_out_time",
                "guests",
                "total_price",
                "currency",
            )
        },
    )
    from .morning07_history_candidate import complete_known_failure

    if direct_binding is None and complete_known_failure(prior):
        # Still no retry/SEND grant: fresh READscope14 and Root basis/claim required.
        result["legacy_state"] = "failed"
    # A marked lineage cannot be used to adopt a parallel legacy attempt.
    if source.SOURCES["07"][3].objects.filter(stay=stay).exists():
        result.update(domain_authorized=False, legacy_state="unknown")
        result["blockers"].append("parallel_legacy_attempt")
    if kind == "status_cancelled":
        from .website_cancellation_source_v2 import verified_fields

        result.update(verified_fields(stay, event, "07"))
        result["domain_authorized"] = (
            result["domain_authorized"] and result.get("final_cancellation_verified") is True
        )
    if kind == "loyalty_invitation":
        from .morning07_booking_invitation import enrich

        invitation_stay = copy(stay)
        invitation_stay.guest_email = snapshot.payload["guest_email"]
        invitation_stay.guest_language = snapshot.payload["guest_language"]
        enrich(result, invitation_stay, slot, prior, direct_binding=direct_binding)
    if direct_binding is None:
        from .message_receipts import projected_expectation

        result["receipt_expectation"] = projected_expectation(result)
    return source.scoped_facts(result)


def render_event(event, facts):
    """Use retained Site personal fields while keeping current live guards separate."""
    stay = event.stay
    snapshot = stay.communication_events.get(pk=facts["render_source_event_id"])
    projected = copy(event)
    projected.payload = snapshot.payload
    projected.stay = copy(stay)
    projected.stay.guest_name = snapshot.payload["guest_name"]
    projected.stay.guest_language = snapshot.payload["guest_language"]
    return projected


def variables(event, facts, *, retained_reference=None):
    from .website_financial_source_v2 import _variables

    selected = render_event(event, facts)
    result = _variables(
        selected.stay, "07", selected.payload["listing_name"], display_source=selected.payload
    )
    # This alias is selected only from the authenticated durable Root prepare in policy().
    # Existing prepared0 docs retain AM; Source20's new docs use the exact Hostaway ID.
    from .morning_hostaway import booking_state
    from .references import hostaway_number

    operation = booking_state(selected.stay)
    number = hostaway_number(operation.get("reservation_id"))
    legacy = "AM-" + str(selected.stay.pk)[:8]
    if (
        operation.get("state") in {"confirmed", "cancelled"}
        and number
        and isinstance(retained_reference, str)
        and retained_reference in {number, legacy}
    ):
        result["booking_reference"] = retained_reference
    return result


def policy(event, source_facts, context, **options):
    from . import website_template_selector_v2 as selector
    from .website_access_source_v2 import access_source_values

    if not isinstance(context, dict) or not context.get("render_source_event_id"):
        return None
    fresh = facts(
        event.stay,
        source_facts["job_sha256"],
        render_source_event_id=context["render_source_event_id"],
        prepared_at_epoch=options.get("retained_at"),
    )
    if (
        not fresh
        or fresh["domain_authorized"] is not True
        or any(
            fresh.get(k) != source_facts.get(k)
            for k in (
                "reservation_key",
                "reservation_revision",
                "recipient_ref",
                "source_event_key",
                "job_sha256",
                "source_message_type",
                "purpose",
                "language",
                "render_source_event_id",
            )
        )
    ):
        return None
    bound = selector.match_context({**fresh, "source_family": "lsa07"}, context)
    values = bound.get("values")
    if fresh["source_message_type"] == "loyalty_invitation":
        if values != fresh.get("variables") or bound.get("loyalty_identity") != fresh.get(
            "loyalty_identity"
        ):
            return None
    else:
        if not isinstance(values, dict) or any(
            k in values and values[k] != v
            for k, v in variables(
                event, fresh, retained_reference=values.get("booking_reference")
            ).items()
        ):
            return None
        if (
            fresh["source_message_type"] == "checkin_guide"
            and access_source_values(event, fresh, bound).get("available") is not True
        ):
            return None
    selected = selector.select_source_message({**fresh, "source_family": "lsa07"}, bound, **options)
    return {
        "language": fresh["language"],
        "message": selected.message,
        "render_policy_ref": selected.selection_ref,
    }


def facts_for_row(row):
    from apps.properties.models import Property

    from .models import MorningStay

    property_id = MorningStay.objects.values_list("property_id", flat=True).get(pk=row.stay_id)
    Property.objects.select_for_update().get(pk=property_id)
    stay = MorningStay.objects.select_for_update().select_related("property").get(pk=row.stay_id)
    result = facts(stay, row.job_sha256)
    if not result or any(
        (
            result["source_message_type"] != row.message_type,
            result["source_event_key"] != f"website:07:core:{row.event_id}",
            result["reservation_revision"] != row.revision,
            result["expires_at"] != row.expires_at.isoformat(),
            result["source_occurred_at"] != row.source_occurred_at.isoformat(),
            result["not_before"] != row.not_before.isoformat(),
        )
    ):
        return None
    event = stay.communication_events.get(pk=row.event_id)
    event.stay = stay
    return event, result


def register(event):
    """Explicit future producer entry point; existing capture never calls it."""
    from .message_relay_models import WebsiteMessageRelay
    from .message_source_relay import producer_enabled as enabled

    if not enabled():
        return []
    pair = current(event.stay)
    if not pair or pair[0].pk != event.pk:
        return []
    latest, basis = pair
    rows = []
    for kind in basis["proposed_message_types"]:
        slot, bound = identity(event.stay, latest, basis, kind)
        row, created = WebsiteMessageRelay.objects.get_or_create(
            scenario="07",
            financial=False,
            event_id=slot.pk,
            message_type=kind,
            recipient_epoch_id=basis["recipient_epoch"]["event_id"],
            defaults={
                "stay_id": event.stay_id,
                "revision": str(slot.revision),
                "job_sha256": bound["job_sha256"],
                "source_occurred_at": slot.created_at,
                "not_before": slot.created_at,
                "expires_at": event.stay.ends_at,
            },
        )
        from apps.notifications.direct_message_ownership import mark_new_relay

        mark_new_relay(row, "morning07", created=created)
        rows.append(row)
    return rows
