"""Local, unpublished S07 lineage proposal for a marked new-cohort consumer.

Input must be persisted MorningCommunicationEvents from Site01, not caller JSON.
The output is compatibility data, never READ/ACK/claim or dispatch authority.
It leaves original payloads, financial proofs, ledgers and all S08 code intact.
"""

import json
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from apps.core.phone_numbers import normalize_phone_number

CONTRACT = "site01-morning07-lifecycle-candidate-1"
CORE = ("status_new", "house_rules", "checkin_guide")
MATERIAL = ("listing_map_id", "timezone", "guests", "total_price", "currency")


def _scope(event):
    p = event.payload
    if (
        p.get("source") != "morning07"
        or p.get("reservation_key") != "morning07:" + str(event.stay_id)
        or p.get("morning_stay_id") != str(event.stay_id)
        or p.get("source_event_id") != str(event.pk)
        or p.get("source_revision") != event.revision
        or event.revision < 1
        or p.get("contract_version") != 2
        or p.get("booking_verified") is not True
        or p.get("event_type") not in {"new", "modified", "cancelled"}
        or type(p.get("hostaway_reservation_id")) is not int
        or p["hostaway_reservation_id"] <= 0
    ):
        raise ValueError("s07_persisted_source_required")
    UUID(str(event.pk))
    starts, ends = (
        datetime.fromisoformat(p[k].replace("Z", "+00:00")) for k in ("starts_at", "ends_at")
    )
    if starts.utcoffset() is None or ends.utcoffset() is None or ends <= starts:
        raise ValueError("s07_aware_window_required")
    return p, normalize_phone_number(p["phone"]), (starts, ends)


def _ref(event):
    if event.created_at.utcoffset() is None:
        raise ValueError("s07_original_event_clock_required")
    return {
        "event_id": str(event.pk),
        "revision": str(event.revision),
        "occurred_at": event.created_at.astimezone(UTC).isoformat(),
    }


def project(event, *, previous_event=None, previous_basis=None):
    """Propose independent update/dispatch/recipient references using real UUIDs.

    A personal update still has its own data event and timestamp. It retains the
    dispatch and recipient references. The integer recipient generation remains
    Source20-owned. A genuine phone change has a new real recipient-epoch event,
    even if the phone later returns to an earlier number. No retry creates an
    epoch, event or message identity here.
    """
    p, phone, window = _scope(event)
    ref = _ref(event)
    created = previous_event is None
    if created:
        if previous_basis is not None or event.revision != 1 or p["event_type"] != "new":
            raise ValueError("s07_new_cohort_only_no_history_adoption")
        origin = dispatch = recipient = ref
        personal = timing = phone_changed = False
        change = "created"
        kinds = [*CORE, "loyalty_invitation"]
    else:
        before, old_phone, old_window = _scope(previous_event)
        if (
            event.stay_id != previous_event.stay_id
            or p["hostaway_reservation_id"] != before["hostaway_reservation_id"]
            or any(p.get(k) != before.get(k) for k in MATERIAL)
            or not isinstance(previous_basis, dict)
            or previous_basis.get("contract_version") != CONTRACT
            or previous_basis.get("latest_update") != _ref(previous_event)
            or previous_basis.get("reservation_key") != p["reservation_key"]
        ):
            raise ValueError("s07_lineage_or_material_scope_mismatch")
        if event.pk == previous_event.pk and p == before:
            result = deepcopy(previous_basis)
            result.update(change="duplicate", proposed_message_types=[])
            return result
        if event.revision != previous_event.revision + 1:
            raise ValueError("s07_ordered_source_update_required")
        timing = window != old_window
        phone_changed = phone != old_phone
        cancelled = p["event_type"] == "cancelled"
        newly_cancelled = cancelled and before["event_type"] != "cancelled"
        if before["event_type"] == "cancelled" and not cancelled:
            raise ValueError("s07_reopening_requires_source_contract")
        personal = any(
            p.get(k) != before.get(k) for k in ("guest_name", "guest_email", "guest_language")
        )
        origin = previous_basis["booking_created"]
        dispatch = (
            ref if timing or phone_changed or newly_cancelled else previous_basis["dispatch_event"]
        )
        recipient = ref if phone_changed else previous_basis["recipient_epoch"]
        change = (
            "cancelled"
            if newly_cancelled
            else "recipient_changed"
            if phone_changed
            else "timing_changed"
            if timing
            else "personal_updated"
            if personal
            else "source_refreshed"
        )
        # A booking invitation has one creation slot, not another slot per phone.
        kinds = list(CORE) if phone_changed else ["status_modified"] if timing else []
        if cancelled:
            kinds = ["status_cancelled"] if newly_cancelled or phone_changed else []
    return {
        "contract_version": CONTRACT,
        "reservation_key": p["reservation_key"],
        "booking_created": deepcopy(origin),
        "latest_update": ref,
        "dispatch_event": deepcopy(dispatch),
        "recipient_epoch": deepcopy(recipient),
        "recipient_binding_sha256": sha256(
            (p["reservation_key"] + ":" + phone).encode()
        ).hexdigest(),
        "change": change,
        "personal_changed": personal,
        "timing_changed": timing,
        "normalized_phone_changed": phone_changed,
        "proposed_message_types": kinds,
        "loyalty_once_booking_event_id": origin["event_id"],
        "financial_authority_changed": False,
        "dispatch_allowed": False,
    }


def personal_render_snapshot(event, basis, *, pinned_event_id=None, prepared_at_epoch=None):
    """Read a real Site data event, never recover a name from a planned body.

    A future first ACK pins this real event reference after independent render
    verification. Binding/ACK code does not call this candidate helper yet.
    """
    current, phone, window = _scope(event)
    if basis.get("latest_update") != _ref(event):
        raise ValueError("s07_current_lineage_required")
    snapshot = (
        event.stay.communication_events.filter(pk=pinned_event_id).first()
        if pinned_event_id
        else event
    )
    if snapshot is None:
        raise ValueError("s07_render_snapshot_not_in_stay")
    p, prior_phone, prior_window = _scope(snapshot)
    if (
        snapshot.revision < int(basis["recipient_epoch"]["revision"])
        or snapshot.revision > event.revision
        or phone != prior_phone
        or window != prior_window
        or any(p.get(k) != current.get(k) for k in MATERIAL)
        or p["hostaway_reservation_id"] != current["hostaway_reservation_id"]
        or (
            prepared_at_epoch is not None
            and (
                type(prepared_at_epoch) is not int
                or snapshot.created_at.timestamp() >= prepared_at_epoch + 1
            )
        )
    ):
        raise ValueError("s07_render_snapshot_current_scope_mismatch")
    return {
        "source_event": _ref(snapshot),
        "guest_name": p["guest_name"],
        "language": p["guest_language"],
        "source_state_fingerprint": p["state_fingerprint"],
        "dispatch_allowed": False,
    }


def message_slot(event, basis, purpose):
    """Propose source-owned semantic slots, without changing live facts or jobs.

    Booking loyalty is once per actual creation. Core messages follow the real
    phone epoch, including a return to an earlier number. A schedule update has
    its own real dispatch occurrence. Financial/review resources need their own
    matched source identity and are deliberately outside this candidate.
    """
    p, _, _ = _scope(event)
    if (
        basis.get("contract_version") != CONTRACT
        or basis.get("latest_update") != _ref(event)
        or basis.get("reservation_key") != p["reservation_key"]
    ):
        raise ValueError("s07_current_lineage_required")
    field = {
        "booking_confirmation": "recipient_epoch",
        "house_rules": "recipient_epoch",
        "checkin_guide": "recipient_epoch",
        "booking_change": "dispatch_event",
        "booking_cancellation": "dispatch_event",
        "loyalty_invitation": "booking_created",
    }.get(purpose)
    if field is None:
        raise ValueError("s07_message_slot_source_not_frozen")
    origin = basis[field]
    source = event.stay.communication_events.filter(pk=origin["event_id"]).first()
    if source is None or _ref(source) != origin:
        raise ValueError("s07_message_slot_source_mismatch")
    version = "site01-morning07-message-slot-2"
    preimage = [version, p["reservation_key"], purpose, origin["event_id"]]
    return {
        "semantic_key": sha256(json.dumps(preimage, separators=(",", ":")).encode()).hexdigest(),
        "semantic_key_version": version,
        "source_slot_event_id": origin["event_id"],
        "dispatch_allowed": False,
    }
