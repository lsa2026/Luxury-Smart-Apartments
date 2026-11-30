"""S07-only data-update compatibility; no producer calls register in this patch.

Only a new explicitly marked source lineage may use this branch. Existing
bookings/dispatches, S08 and Root message/receipt authority are not adopted.
"""

from uuid import UUID

from django.utils import timezone

from . import message_source_authorization as source
from . import morning07_communications as comms
from . import morning07_lifecycle_candidate as lifecycle
from .message_relay_models import WebsiteMessageRelay

MARKER = "unified-morning-2"
KIND = "source_update"
ACK_KEYS = {
    "contract_version",
    "relay_ref",
    "job_sha256",
    "accepted",
    "status",
    "request_id",
    "source_updated",
    "master_row_id",
    "source_revision",
}


def source_snapshot(event):
    """Current captured data, separate from a retained message's render event.

    Payment-only bookkeeping intentionally creates no communication event, so
    refresh those two fields using the same current source checks as capture.
    No capability, journal, notes or provider access material enters this view.
    Callers must first validate that event is the current typed Site snapshot.
    """
    result = dict(event.payload)
    result["payment_verified"] = comms.verified_payment(event.stay)
    if result.get("contract_version") == 2:
        result["payment_status"] = "paid" if event.stay.paid_at else "unpaid"
    return result


def key(event):
    return f"lsa07:{event.stay_id}:source_update:{event.revision}"


def lineage(event):
    if event.payload.get("morning_source_version") != MARKER:
        return None
    rows = list(
        event.stay.communication_events.filter(revision__lte=event.revision).order_by("revision")[
            :257
        ]
    )
    if not rows or len(rows) > 256 or rows[-1].pk != event.pk:
        return None
    previous, basis = None, None
    for item in rows:
        if item.payload.get("morning_source_version") != MARKER:
            return None
        basis = lifecycle.project(item, previous_event=previous, previous_basis=basis)
        previous = item
    return basis


def read_facts(stay, event, locator):
    if locator != source.sha(key(event)):
        return None
    if (
        event.stay_id != stay.pk
        or stay.environment != "production"
        or stay.ends_at <= timezone.now()
        or not comms.admitted(stay)
        or not source.current_core(stay, event, comms)
    ):
        return None
    basis = lineage(event)
    if (
        not basis
        or basis["proposed_message_types"]
        or basis["change"] not in {"personal_updated", "source_refreshed"}
    ):
        return None
    facts = source.base_facts(stay, event, "07", locator, "status_modified")
    facts.update(
        contract_version="site01-morning07-source-update-1",
        source_message_type=KIND,
        purpose=KIND,
        semantic_key=locator,
        semantic_key_version="morning07-data-update-v1",
        receipt_expectation=None,
        morning_source_version=MARKER,
        source_update_authorized=True,
        source_snapshot=source_snapshot(event),
        morning_lifecycle=basis,
        dispatch_allowed=False,
        domain_authorized=False,
        message=None,
        render_policy_ref=None,
        blockers=["source_update_only_no_guest_message"],
    )
    return facts


def register(event):
    """Future capture hook only; deliberately unused by the current producer."""
    from .message_source_relay import enabled

    if not enabled():
        return None
    facts = read_facts(event.stay, event, source.sha(key(event)))
    if facts is None:
        return None
    row, _ = WebsiteMessageRelay.objects.get_or_create(
        scenario="07",
        financial=False,
        event_id=event.pk,
        message_type=KIND,
        defaults={
            "stay_id": event.stay_id,
            "revision": str(event.revision),
            "job_sha256": facts["job_sha256"],
            "source_occurred_at": event.created_at,
            "not_before": event.created_at,
            "expires_at": event.stay.ends_at,
        },
    )
    return row


def valid_ack(row, body):
    if (
        row.scenario != "07"
        or row.financial
        or row.message_type != KIND
        or not isinstance(body, dict)
        or set(body) != ACK_KEYS
        or body.get("contract_version") != "site01-source-relay-ack-2"
        or body.get("relay_ref") != str(row.pk)
        or body.get("job_sha256") != row.job_sha256
        or body.get("accepted") is not False
        or body.get("status") != "source_updated"
        or body.get("request_id") is not None
        or body.get("source_updated") is not True
        or type(body.get("source_revision")) is not str
        or body["source_revision"] != row.revision
        or not isinstance(body.get("master_row_id"), str)
    ):
        return False
    try:
        master = UUID(body["master_row_id"])
        return master.int != 0 and str(master) == body["master_row_id"]
    except ValueError:
        return False
