"""Scoped physical receipt import and ephemeral READ refresh over existing HTTP."""

import httpx
from django.conf import settings
from django.core import signing
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from . import morning07_attempt_candidate as authority
from .morning07_history_candidate import Incomplete, merge


def active(expectation):
    return bool(
        expectation.identity.get("scenario") == "07"
        and expectation.identity.get("source_family") in authority.HEADERS
        and expectation.source_binding.get("morning_source_version") == "unified-morning-2"
    )


@sensitive_variables()
def scan(request_id, capability):
    from .message_receipts import fetch

    frames, after = [], 0
    for _ in range(32):
        try:
            packet = fetch(request_id, capability, physical_after=after)
        except (httpx.TransportError, TimeoutError) as exc:
            raise Incomplete("receipt_scan_incomplete") from exc
        frames.append({"after_ordinal": after, "packet": packet})
        cursor = packet.get("next_after_ordinal")
        if cursor is None:
            return frames
        if type(cursor) is not int or not after < cursor <= 32767:
            raise Incomplete("receipt_scan_incomplete")
        after = cursor
    raise Incomplete("receipt_scan_incomplete")


def import_frames(expectation, frames):
    """Caller owns source/expectation locks. Retain history before its projection."""
    if not active(expectation):
        raise ValueError("s07_physical_scope_required")
    binding = merge(expectation, frames, now_epoch=int(timezone.now().timestamp()))
    history = binding["s07_attempt_history"]
    state = history["current_state"]
    observations = [o for row in history["physical"].values() for o in row["observations"]]
    candidates = [o for o in observations if o["state"] == state]
    if not candidates:
        candidates = observations
    selected = max(candidates, key=lambda o: o["observed_at_epoch"] or -1) if candidates else {}
    expectation.source_binding = binding
    expectation.attempts_claimed = history["complete_through_ordinal"]
    expectation.state = {"known_failed": "failed", "unknown": "uncertain"}.get(state, state)
    expectation.provider_message_id = selected.get("provider_message_id") or ""
    expectation.wamid = selected.get("wamid") or ""
    expectation.receipt_evidence_ref = selected.get("receipt_evidence_ref") or ""
    expectation.observed_at_epoch = selected.get("observed_at_epoch")
    from .morning07_retry_wake import capture

    capture(expectation)
    expectation.save(
        update_fields=[
            "source_binding",
            "attempts_claimed",
            "state",
            "provider_message_id",
            "wamid",
            "receipt_evidence_ref",
            "observed_at_epoch",
        ]
    )
    from .website_loyalty_source_v2 import project_receipt

    project_receipt(expectation)
    return expectation.state


@sensitive_variables()
def refresh(request_id, capability, *, frames=None):
    from . import message_source_relay as relay
    from .message_receipt_models import WebsiteMessageExpectation
    from .website_loyalty_source_v2 import source_lock

    pointer = WebsiteMessageExpectation.objects.get(pk=request_id)
    if not active(pointer):
        return None
    if frames is None:
        frames = scan(request_id, capability)
    with source_lock(is_loyalty=pointer.relay.message_type == "loyalty_invitation"):
        row = relay.WebsiteMessageRelay.objects.select_for_update().get(pk=pointer.relay_id)
        expectation = WebsiteMessageExpectation.objects.select_for_update().get(pk=request_id)
        import_frames(expectation, frames)
        current = relay.current_event(row)
        if current is None or not relay.enabled():
            return None
        _, facts = current
        if (
            expectation.state not in {"prepared", "failed"}
            or facts.get("domain_authorized") is not True
        ):
            return None
        try:
            return authority.issue(
                expectation,
                facts,
                family=expectation.identity["source_family"],
                now_epoch=int(timezone.now().timestamp()),
                message_expires_at_epoch=int(parse_datetime(facts["expires_at"]).timestamp()),
            )
        except ValueError:
            return None


@sensitive_variables()
def read_source(capability, *, family, locator):
    """Resolve one fresh bound READ scope; never accept arbitrary source metadata."""
    from copy import copy

    from django.db import transaction

    from . import message_source_relay as relay
    from .message_receipt_models import WebsiteMessageExpectation

    try:
        scope = authority.read(
            capability, family=family, job_sha256=locator, now_epoch=int(timezone.now().timestamp())
        )
    except signing.BadSignature:
        return None  # A legacy event token may still be valid in its own scope.
    if not relay.enabled() or not settings.MORNING07_N8N_ENABLED:
        raise ValueError("s07_source_paused")
    with transaction.atomic():
        expectation = WebsiteMessageExpectation.objects.select_related("relay").get(
            request_id=scope["request_id"], expectation_ref=scope["expectation_ref"]
        )
        ordinal = scope["next_attempt_ordinal"]
        same_inflight = False
        if expectation.attempts_claimed == ordinal and expectation.state == "uncertain":
            history = expectation.source_binding.get("s07_attempt_history", {})
            observations = history.get("physical", {}).get(str(ordinal), {}).get("observations", [])
            last = observations[-1] if observations else {}
            same_inflight = (
                history.get("complete_through_ordinal") == ordinal
                and history.get("any_delivered_or_read") is False
                and not any(o.get("state") in {"sent", "delivered", "read"} for o in observations)
                and last.get("state") == "sending"
                and not last.get("provider_message_id")
                and not last.get("wamid")
            )
        if not active(expectation) or any(
            (
                expectation.identity["source_family"] != family,
                expectation.identity["job_sha256"] != locator,
                expectation.prepare_ref != scope["prepare_ref"],
                expectation.identity["content_digest"] != scope["content_digest"],
                expectation.attempts_claimed + 1 != ordinal and not same_inflight,
            )
        ):
            raise ValueError("s07_read_binding_mismatch")
        pair = relay.current_event(expectation.relay)
        if not pair:
            raise ValueError("s07_read_current_source_changed")
        _, facts = pair
        checked = copy(expectation)
        if same_inflight:
            # This existing READ still describes physical N after its durable
            # self-claim; it never mints N+1 or grants provider POST. Root must
            # prove its own claim/phase. Unknown POST outcomes remain blocked.
            checked.state = "prepared"
        authority._scope(checked, facts, family)
        if any(
            (
                facts["reservation_key"] != scope["reservation_key"],
                facts["reservation_revision"] != scope["dispatch_revision"],
                authority.sha256(
                    (facts["reservation_key"] + ":" + facts["recipient_e164"]).encode()
                ).hexdigest()
                != scope["recipient_binding_sha256"],
            )
        ):
            raise ValueError("s07_read_current_recipient_changed")
        return {**facts, "attempt_read_scope": scope}
