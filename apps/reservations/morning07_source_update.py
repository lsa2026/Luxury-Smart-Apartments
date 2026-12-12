"""S07-only data-update compatibility; no producer calls register in this patch.

Only a new explicitly marked source lineage may use this branch. Existing
bookings/dispatches, S08 and Root message/receipt authority are not adopted.
"""

from uuid import UUID

import httpx
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from . import message_source_authorization as source
from . import morning07_communications as comms
from . import morning07_lifecycle_candidate as lifecycle
from .message_relay_models import WebsiteMessageRelay

MARKER = "unified-morning-2"
DIRECT = "site01-direct-n8n-1"
PROJECTION = "site01-direct-morning-projection-1"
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
    direct = event.payload.get("direct_message_transport_version") == DIRECT
    if (
        not basis
        or not direct
        and (
            basis["proposed_message_types"]
            or basis["change"] not in {"personal_updated", "source_refreshed"}
        )
    ):
        return None
    facts = source.base_facts(stay, event, "07", locator, "status_modified", direct=direct)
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
    if direct:
        facts["direct_projection_version"] = PROJECTION
    return facts


def register(event):
    """Future capture hook only; deliberately unused by the current producer."""
    from apps.notifications.direct_message_auth import new_rows_are_direct

    from .message_source_relay import enabled

    direct = event.payload.get("direct_message_transport_version") == DIRECT
    if not enabled() and not (direct and new_rows_are_direct()):
        return None
    facts = read_facts(event.stay, event, source.sha(key(event)))
    if facts is None:
        return None
    row, created = WebsiteMessageRelay.objects.get_or_create(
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
    if direct and created:
        from apps.notifications.direct_message_ownership import mark_new_relay

        if mark_new_relay(row, "morning07", created=created):
            row.direct_transport["projection_only"] = PROJECTION
            row.save(update_fields=["direct_transport", "updated_at"])
    return row


@sensitive_variables()
def forward_direct_due(*, client=None, limit=1, stay_id=None):
    """Persist new direct captures through Main07/ACK9 before guest dispatch.

    Same relay worker and existing endpoint; no template, Root, or provider.
    A missing ACK retries the idempotent data projection with the same identity.
    This is never a retry of a guest message or an ambiguous provider POST.
    """
    from apps.notifications.direct_message_auth import enabled
    from apps.notifications.direct_message_ownership import owns

    from .message_source_relay import V2_RELAY_URLS, post_source
    from .models import MorningStay

    if not enabled():
        return 0
    candidates = WebsiteMessageRelay.objects.filter(
        scenario="07",
        message_type=KIND,
        financial=False,
        state__in=["pending", "forwarding"],
        direct_transport__projection_only=PROJECTION,
        not_before__lte=timezone.now(),
    ).order_by("updated_at", "created_at")
    if stay_id is not None:
        candidates = candidates.filter(stay_id=stay_id)
    processed = 0
    for identifier in candidates.values_list("pk", flat=True)[:30]:
        if processed >= limit:
            break
        with transaction.atomic():
            row = candidates.select_for_update(skip_locked=True).filter(pk=identifier).first()
            if row is None:
                continue
            stay = MorningStay.objects.select_related("property").get(pk=row.stay_id)
            event = stay.communication_events.get(pk=row.event_id)
            facts = read_facts(stay, event, row.job_sha256)
            if (
                not owns(row, "morning07")
                or not facts
                or facts.get("direct_projection_version") != PROJECTION
                or str(event.revision) != row.revision
                or event.created_at != row.source_occurred_at
                or row.not_before != event.created_at
                or row.expires_at != stay.ends_at
            ):
                row.state, row.reason = "stale", "direct_projection_source_changed"
                row.save(update_fields=["state", "reason", "updated_at"])
                continue
            row.state = "forwarding"
            row.direct_transport["projection_attempts"] = (
                row.direct_transport.get("projection_attempts", 0) + 1
            )
            row.save(update_fields=["direct_transport", "state", "updated_at"])
        body = {
            "contract_version": "site01-source-relay-2",
            "relay_ref": str(row.pk),
            "scenario": "07",
            "source_kind": "core",
            "source_event_id": str(event.pk),
            "source_event_key": facts["source_event_key"],
            "source_occurred_at": row.source_occurred_at.isoformat(),
            "job_sha256": row.job_sha256,
            "source_message_type": KIND,
            "reservation_revision": row.revision,
            "not_before": row.not_before.isoformat(),
            "expires_at": row.expires_at.isoformat(),
        }
        state, reason = "pending", "direct_projection_ack_unverified"
        try:
            reply = post_source(V2_RELAY_URLS["07"], body, comms.event_token(event), client=client)
            if reply.status_code in {200, 202} and valid_ack(row, reply.json()):
                state, reason = "satisfied", "source_updated"
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
        WebsiteMessageRelay.objects.filter(pk=row.pk, state="forwarding").update(
            state=state, reason=reason, updated_at=timezone.now()
        )
        processed += 1
    return processed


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
