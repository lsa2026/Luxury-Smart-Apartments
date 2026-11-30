"""Local, unpublished S07 lineage proposal for a marked new-cohort consumer.

Input must be persisted MorningCommunicationEvents from Site01, not caller JSON.
The output is compatibility data, never READ/ACK/claim or dispatch authority.
It leaves original payloads, financial proofs, ledgers and all S08 code intact.
"""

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
        or p.get("event_type") not in {"new", "modified"}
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
        personal = any(
            p.get(k) != before.get(k) for k in ("guest_name", "guest_email", "guest_language")
        )
        origin = previous_basis["booking_created"]
        dispatch = ref if timing or phone_changed else previous_basis["dispatch_event"]
        recipient = ref if phone_changed else previous_basis["recipient_epoch"]
        change = (
            "recipient_changed"
            if phone_changed
            else "timing_changed"
            if timing
            else "personal_updated"
            if personal
            else "source_refreshed"
        )
        # A booking invitation has one creation slot, not another slot per phone.
        kinds = list(CORE) if phone_changed else ["status_modified"] if timing else []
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
