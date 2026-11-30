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


def facts(stay, locator, *, render_source_event_id=None, prepared_at_epoch=None):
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

    prior = WebsiteMessageExpectation.objects.filter(
        relay__scenario="07", relay__stay_id=stay.pk, relay__job_sha256=locator
    ).first()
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
    result = source.base_facts(stay, slot, "07", locator, kind)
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
        legacy_state=source.legacy_state(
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
    if prior and prior.state == "failed" and prior.attempts_claimed > 0:
        history = prior.source_binding.get("s07_attempt_history", {})
        if (
            history.get("request_id") == prior.request_id
            and history.get("prepare_ref") == prior.prepare_ref
            and history.get("content_digest") == prior.identity["content_digest"]
            and history.get("complete_through_ordinal") == prior.attempts_claimed
            and history.get("current_state") == "known_failed"
            and history.get("any_delivered_or_read") is False
        ):
            # A complete authenticated own-message history is a known failure,
            # not an opaque legacy attempt. This is still no retry/SEND grant;
            # fresh READscope14 and Root's current basis/claim remain required.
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
        enrich(result, invitation_stay, slot, prior)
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


def variables(event, facts):
    from .website_financial_source_v2 import _variables

    selected = render_event(event, facts)
    return _variables(selected.stay, "07", selected.payload["listing_name"])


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
            k in values and values[k] != v for k, v in variables(event, fresh).items()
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
    from .message_source_relay import enabled

    if not enabled():
        return []
    pair = current(event.stay)
    if not pair or pair[0].pk != event.pk:
        return []
    latest, basis = pair
    rows = []
    for kind in basis["proposed_message_types"]:
        slot, bound = identity(event.stay, latest, basis, kind)
        row, _ = WebsiteMessageRelay.objects.get_or_create(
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
        rows.append(row)
    return rows
