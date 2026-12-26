"""Submit direct messages and reconcile uncertain submissions."""

import logging
from collections import Counter
from datetime import timedelta
from time import monotonic

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from apps.reservations.message_relay_models import WebsiteMessageRelay

from . import direct_message_client as carrier
from .direct_message_auth import enabled
from .direct_message_current import SOURCES, current
from .direct_message_ownership import VERSION, owns
from .direct_message_receipts import record_relay
from .direct_message_status import TOKEN, arm

logger = logging.getLogger(__name__)

EXAMINE_LIMIT = 8
EXPIRY_LIMIT = 4
# Leave 5 seconds before the periodic task's soft limit. Reserve the existing
# connect/read allowance and a little room to persist the submission result.
CYCLE_SECONDS = 50
SUBMIT_RESERVE_SECONDS = 40

SITE_PAYMENT = Q(
    scenario="01",
    financial=True,
    payment_request_delivery__isnull=False,
    direct_transport__source="payment_request",
)
MORNING_PAYMENT = Q(scenario="07", direct_transport__source="morning07")
PAYMENT_KINDS = Q(message_type__in=["payment_link", "payment_success"])
EXACT_WAKE = (SITE_PAYMENT & Q(message_type="payment_link")) | (Q(scenario="07") & PAYMENT_KINDS)
URGENT = (SITE_PAYMENT | MORNING_PAYMENT) & PAYMENT_KINDS
LEGACY_PRIORITY = (SITE_PAYMENT & Q(message_type="payment_link", reason="")) | Q(
    scenario="07",
    message_type="payment_link",
    reason__in=["", "direct_source_projection_pending"],
)


def _direct_relays():
    return WebsiteMessageRelay.objects.filter(direct_transport__owner="n8n_ycloud").exclude(
        message_type="source_update"
    )


def _priority(predicate):
    return Case(When(predicate, then=Value(0)), default=Value(1), output_field=IntegerField())


def _candidate_ids(rows, now, *, bounded, exact, limit):
    if not bounded:
        return list(
            rows.order_by(
                _priority(LEGACY_PRIORITY), "updated_at", "not_before", "created_at"
            ).values_list("pk", flat=True)[:limit]
        )
    rows = rows.filter(
        request_id="",
        status_check_count=0,
        direct_transport__contract_version=VERSION,
        direct_transport__source__in=list(SOURCES),
    ).exclude(direct_transport__has_key="result")
    expired = list(
        rows.filter(expires_at__lte=now)
        .order_by("expires_at", "created_at", "pk")
        .values_list("pk", flat=True)[: (1 if exact else EXPIRY_LIMIT)]
    )
    if exact and expired:
        return expired
    # Reserve one phase in each four-minute UTC period for ordinary work when
    # both classes are ready. Other phases prefer the two urgent payment kinds.
    ordinary_turn = int(now.timestamp()) // 60 % 4 == 3
    ready = rows.filter(expires_at__gt=now).filter(
        Q(next_forward_at__isnull=True) | Q(next_forward_at__lte=now)
    )
    return expired + list(
        ready.order_by(
            _priority(~URGENT if ordinary_turn else URGENT), "not_before", "pk"
        ).values_list("pk", flat=True)[: (1 if exact else EXAMINE_LIMIT - len(expired))]
    )


def _defer(row, reason, *, bounded, extra_fields=()):
    row.reason = reason
    fields = ["reason", "updated_at", *extra_fields]
    if bounded:
        step = min(row.forward_deferrals, 3)
        row.forward_deferrals = min(row.forward_deferrals + 1, 4)
        row.next_forward_at = min(row.expires_at, timezone.now() + timedelta(minutes=2**step))
        fields += ["forward_deferrals", "next_forward_at"]
    row.save(update_fields=fields)


def _expire(row):
    row.state = "stale"
    row.reason = "source_changed_or_expired"
    row.save(update_fields=["state", "reason", "updated_at"])


def _local_snapshot(row, source):
    if source == "morning07" and row.message_type == "loyalty_invitation":
        from apps.reservations.morning07_booking_invitation import prepare

        prepare(row)
    return current(source, str(row.pk))


def _consume_invitation(row, source):
    if source != "morning07" or row.message_type != "loyalty_invitation":
        return True
    from apps.reservations.morning07_booking_invitation import consume_direct

    row.refresh_from_db(fields=["direct_transport"])
    consumed = consume_direct(row)
    return consumed == "eligible" or (
        consumed == "duplicate"
        and carrier.source_wait(row.direct_transport.get("source_wait"), source, row.pk, "submit")
    )


def _can_submit(deadline):
    return deadline is None or deadline - monotonic() >= SUBMIT_RESERVE_SECONDS


def _has_evidence(row, source):
    if row.request_id or row.direct_transport.get("result") or row.status_check_count:
        return True
    return row.next_status_check_at is not None and not carrier.source_wait(
        row.direct_transport.get("source_wait"), source, row.pk, "submit"
    )


@transaction.atomic
def _claim(rows, identifier, *, bounded, deadline):
    now = timezone.now()
    row = rows.select_for_update(skip_locked=True).filter(pk=identifier).first()
    if row is None:
        return None, "locked_or_changed"
    source = row.direct_transport.get("source")
    if bounded:
        if source not in SOURCES or not owns(row, source) or _has_evidence(row, source):
            return None, "ownership_or_evidence"
        if row.expires_at <= now:
            if WebsiteMessageExpectation.objects.filter(relay=row).exists():
                return None, "ownership_or_evidence"
            _expire(row)
            return None, "expired"
        if row.next_forward_at and row.next_forward_at > now:
            return None, "deferred"
        if not _can_submit(deadline):
            return None, "time_budget"
    try:
        # A database exception in a source check must roll back its savepoint
        # before this transaction can record the deferral.
        with transaction.atomic():
            snapshot = _local_snapshot(row, source)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        _defer(row, "direct_source_unavailable", bounded=bounded)
        return None, "source_unavailable"
    if snapshot["state"] == "not_needed":
        row.state = "stale"
        _defer(row, "direct_not_needed", bounded=False, extra_fields=("state",))
        return None, "not_needed"
    if snapshot["state"] != "ready":
        _defer(row, "direct_" + snapshot["state"], bounded=bounded)
        return None, "source_not_ready"
    if bounded and not _can_submit(deadline):
        return None, "time_budget"
    if bounded and row.expires_at <= timezone.now():
        _expire(row)
        return None, "expired"
    if not _consume_invitation(row, source):
        if bounded:
            _defer(row, "direct_source_not_ready", bounded=True)
        return None, "invitation_not_due"
    row.state = "forwarding"
    arm(row)
    return row, "claimed"


@transaction.atomic
def _requeue_projection_pending(rows, row, evidence, *, bounded):
    pending = rows.select_for_update().filter(pk=row.pk, state="forwarding", request_id="").first()
    if pending is None or pending.direct_transport.get("result"):
        return
    pending.direct_transport["source_wait"] = evidence
    pending.state = "pending"
    fields = ["direct_transport", "state"]
    if bounded:
        # The validated pre-claim response proves no send was started. Disable the
        # check armed for that handoff. The next real claim arms its own check.
        pending.direct_transport.pop(TOKEN, None)
        pending.next_status_check_at = None
        fields.append("next_status_check_at")
    _defer(pending, "direct_source_projection_pending", bounded=bounded, extra_fields=fields)


@transaction.atomic
def _release_unstarted(rows, row, *, expired):
    locked = (
        rows.select_for_update()
        .filter(
            pk=row.pk,
            state="forwarding",
            request_id="",
            status_check_count=0,
            direct_transport__deferred_status_token=row.direct_transport[TOKEN],
        )
        .exclude(direct_transport__has_key="result")
        .first()
    )
    if locked is None:
        return
    if expired:
        _expire(locked)
        return
    locked.direct_transport.pop(TOKEN, None)
    locked.next_status_check_at = None
    locked.state = "pending"
    locked.save(update_fields=["state", "direct_transport", "next_status_check_at", "updated_at"])


def _dispatch(rows, row, *, client, bounded):
    source = row.direct_transport["source"]
    try:
        value = carrier.call(source, row.pk, "submit", client=client)
        record_relay(value)
        return "submitted"
    except carrier.SourceProjectionPending as wait:
        _requeue_projection_pending(rows, row, wait.evidence, bounded=bounded)
        return "projection_pending"
    except Exception:
        # A callback may already have won. Only the still-forwarding claim can
        # become uncertain, and only the existing reconciliation path may act.
        rows.filter(pk=row.pk, state="forwarding").update(
            state="uncertain", reason="direct_submit_unverified", updated_at=timezone.now()
        )
        return "submission_unverified"


def forward_due(*, client=None, limit=1, relay_id=None, deadline=None):
    if not enabled() or limit <= 0:
        return 0
    bounded = settings.DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED
    started = monotonic()
    if bounded and deadline is None:
        deadline = started + CYCLE_SECONDS
    scoped = _direct_relays()
    if relay_id is not None:
        scoped = scoped.filter(pk=relay_id).filter(EXACT_WAKE)
    now = timezone.now()
    due = scoped.filter(state="pending", not_before__lte=now)
    counts = Counter()
    processed = 0
    queue_wait_seconds = None
    candidates = _candidate_ids(due, now, bounded=bounded, exact=relay_id is not None, limit=limit)
    for identifier in candidates:
        if bounded and monotonic() >= deadline:
            counts["time_budget"] += 1
            break
        row, outcome = _claim(due, identifier, bounded=bounded, deadline=deadline)
        counts[outcome] += 1
        if row is not None:
            # Recheck the persisted window immediately before crossing the
            # network, even when on_commit bookkeeping took longer than usual.
            if bounded:
                expired = row.expires_at <= timezone.now()
                if expired or (
                    row.message_type != "loyalty_invitation" and not _can_submit(deadline)
                ):
                    _release_unstarted(scoped, row, expired=expired)
                    counts["expired_after_claim" if expired else "time_budget"] += 1
                    if not expired:
                        break
                    continue
            queue_wait_seconds = max(
                0, (timezone.now() - max(row.created_at, row.not_before)).total_seconds()
            )
            counts[_dispatch(scoped, row, client=client, bounded=bounded)] += 1
            processed += 1
            if bounded:
                break
    if bounded and counts:
        logger.info(
            "direct_relay_cycle exact=%s elapsed_ms=%d attempted=%d queue_wait_s=%s outcomes=%s",
            relay_id is not None,
            (monotonic() - started) * 1000,
            processed,
            round(queue_wait_seconds, 1) if queue_wait_seconds is not None else None,
            dict(counts),
        )
    return processed
