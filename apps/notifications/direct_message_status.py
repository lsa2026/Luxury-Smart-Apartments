"""Resolve a newly submitted relay once using receipt evidence or a status read."""

import logging
import math
from datetime import timedelta
from uuid import uuid4

from celery import current_app
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import direct_message_client as carrier
from .direct_message_auth import enabled
from .direct_message_receipts import record_relay
from .direct_message_status_recovery import QUEUE

logger = logging.getLogger(__name__)
DELAY = timedelta(minutes=10)
CHECK_TIMEOUT = timedelta(seconds=90)
TOKEN = "deferred_status_token"
ACTIVE = ("forwarding", "uncertain", "accepted")


def _armed_rows():
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    return WebsiteMessageRelay.objects.filter(
        direct_transport__owner="n8n_ycloud",
        direct_transport__has_key=TOKEN,
        state__in=ACTIVE,
        next_status_check_at__isnull=False,
    ).exclude(message_type="source_update")


def _publish(relay_id, token, eta):
    from apps.reservations.tasks import check_direct_message_once

    options = {
        **(current_app.conf.broker_transport_options or {}),
        "socket_connect_timeout": 1,
        "socket_timeout": 1,
    }
    with current_app.connection_for_write(connect_timeout=1, transport_options=options) as conn:
        check_direct_message_once.apply_async(
            args=[str(relay_id), token], eta=eta, connection=conn, retry=False, queue=QUEUE
        )


def arm(row):
    """Persist the identity and deadline in the same transaction as forwarding."""
    token = str(uuid4())
    due_at = timezone.now() + DELAY
    row.direct_transport[TOKEN] = token
    row.next_status_check_at = due_at
    row.status_check_count = 0
    row.save(
        update_fields=[
            "state",
            "direct_transport",
            "status_check_count",
            "next_status_check_at",
            "updated_at",
        ]
    )

    def publish_after_commit():
        try:
            _publish(row.pk, token, due_at)
        except Exception:
            # The persisted marker is still eligible for broker reconnect recovery.
            logger.warning("deferred_site_message_status_wakeup_pending")

    transaction.on_commit(publish_after_commit, robust=True)


def _resolved(row):
    result = row.direct_transport.get("result") or {}
    if result.get("delivered") or result.get("read"):
        return True
    history = result.get("history") or []
    if not history or result.get("state") not in {"known_failed", "exhausted"}:
        return False
    latest = history[-1]
    return not result.get("next_action_at") and (
        any(event["status"] == "failed" for event in latest["observations"])
        or (
            latest["failure_kind"] in {"known_prepost_failure", "provider_rejected"}
            and bool(latest["evidence_ref"])
        )
    )


def _alert(row):
    from .services.email import queue_email

    key = (
        f"payment-request-source-attention:{row.payment_request_delivery_id}"
        if row.payment_request_delivery_id
        else f"website-message-status:{row.pk}"
    )
    queue_email(
        message_type="website_message_delivery_unconfirmed",
        recipient=settings.OPERATIONS_EMAIL,
        recipient_source="operations",
        recipient_reference=str(row.pk),
        language="ar",
        idempotency_key=key,
    )


def _close(row):
    row.next_status_check_at = None
    row.save(update_fields=["next_status_check_at"])


def _finish(pk, token):
    with transaction.atomic():
        row = (
            _armed_rows()
            .select_for_update()
            .filter(pk=pk, direct_transport__deferred_status_token=token)
            .first()
        )
        if row is None:
            return
        # A signed receipt can arrive while the status call is in flight.
        if not _resolved(row):
            _alert(row)
            if row.state in {"forwarding", "uncertain"}:
                row.state, row.reason = "uncertain", "direct_status_unverified"
                row.save(update_fields=["state", "reason", "updated_at"])
        _close(row)


def check_once(pk, token, *, client=None):
    """Return a retry delay only for an early or still-running claimed check."""
    if not enabled():
        return 0
    with transaction.atomic():
        row = (
            _armed_rows()
            .select_for_update()
            .filter(pk=pk, direct_transport__deferred_status_token=token)
            .first()
        )
        if row is None:
            return 0
        if _resolved(row):
            _close(row)
            return 0
        now = timezone.now()
        if row.next_status_check_at > now:
            return math.ceil((row.next_status_check_at - now).total_seconds())
        should_check = row.status_check_count == 0
        if should_check:
            # Commit before crossing the network. If the worker dies, a
            # redelivery can finish the alert after the deadline, never recheck.
            row.status_check_count = 1
            row.next_status_check_at = now + CHECK_TIMEOUT
            row.save(update_fields=["status_check_count", "next_status_check_at"])
    if should_check:
        try:
            value = carrier.call(row.direct_transport["source"], row.pk, "status", client=client)
            if str(value.get("business_id")) != str(row.pk):
                raise ValueError("direct_status_business_mismatch")
            record_relay(value)
        except Exception:
            logger.info("deferred_site_message_status_unverified")
    _finish(pk, token)
    return 0


def requeue_armed_checks():
    """Restore delayed tasks on broker connection or reconnection only."""
    if not enabled():
        return 0
    published = 0
    for row in _armed_rows().order_by("pk").iterator(chunk_size=100):
        _publish(row.pk, row.direct_transport[TOKEN], row.next_status_check_at)
        published += 1
    return published
