"""Durable event-only Site proof delivery. No provider mutation or source scan."""

import hashlib
import json
import logging
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from celery import current_app
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.reservations.models import HostawayReservationOperation, Reservation

from . import whatsapp_purchase_route as whatsapp_route
from .direct_ads_business_facts import sign_facts, signing_key
from .hostaway_purchase_identity import in_scope, metadata_operation_locked
from .site_business_facts import build_site_facts

logger = logging.getLogger(__name__)
ENDPOINT = "https://rsqgwepnowpnpealrzbn.supabase.co/functions/v1/ads-hostaway-receiver/site-facts"
ACK_KEYS = {
    "version",
    "status",
    "site_alias",
    "hostaway_id",
    "revision",
    "digest",
    "stored_revision",
}


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _wake(operation_id=None):
    from apps.reservations.tasks import publish_site_business_facts, recover_site_business_facts

    task = publish_site_business_facts if operation_id else recover_site_business_facts
    try:
        # Do not turn a broker outage into a long post-commit request delay.
        options = {
            **(current_app.conf.broker_transport_options or {}),
            "socket_connect_timeout": 1,
            "socket_timeout": 1,
        }
        with current_app.connection_for_write(connect_timeout=1, transport_options=options) as conn:
            task.apply_async(
                args=[str(operation_id)] if operation_id else [], connection=conn, retry=False
            )
        return True
    except Exception:
        logger.warning("site_facts_durable_wakeup_pending")
        return False


def mark_site_events(identities):
    if not settings.ADS_SITE_FACTS_ENABLED:
        return
    for identity in identities:
        try:
            with transaction.atomic():
                reservation = (
                    Reservation.objects.select_for_update(of=("self",))
                    .select_related("property")
                    .get(pk=identity)
                )
                if not in_scope(reservation):
                    continue
                op = metadata_operation_locked(reservation)
                ctx = dict(op.ads_context)
                ctx["hint_generation"] = ctx.get("hint_generation", 0) + 1
                op.ads_context = ctx
                if op.status == "succeeded":
                    op.status = "prepared"
                op.save(update_fields=["ads_context", "status", "updated_at"])
                transaction.on_commit(lambda pk=op.pk: _wake(pk), robust=True)
        except Exception:
            logger.warning("site_facts_event_requires_review")


def validate_ack(ack, pending):
    p = pending["envelope"]["payload"]
    if (
        not isinstance(ack, dict)
        or set(ack) != ACK_KEYS
        or not (
            type(ack["version"]) is int
            and ack["version"] == 1
            and ack["status"] in {"accepted", "duplicate", "superseded"}
            and ack["site_alias"] == p["site_alias"]
            and ack["hostaway_id"] == p["hostaway_id"]
            and type(ack["revision"]) is int
            and ack["revision"] == p["revision"]
            and ack["digest"] == pending["digest"]
            and type(ack["stored_revision"]) is int
            and ack["stored_revision"] >= p["revision"]
        )
    ):
        raise ValueError("site_facts_ack_unverified")
    if ack["status"] != "superseded" and ack["stored_revision"] != p["revision"]:
        raise ValueError("site_facts_ack_unverified")
    return ack


def _finish(pk, lease, *, ack=None, error="", blocked=False):
    with transaction.atomic():
        op = HostawayReservationOperation.objects.select_for_update().get(pk=pk)
        ctx = dict(op.ads_context)
        if ctx.get("lease") != lease:
            return {"status": "stale"}
        ctx.pop("lease", None)
        pending = ctx.get("pending_event")
        if ack and ack["status"] == "superseded":
            blocked, error = True, "site_facts_superseded_requires_review"
        if ack and not blocked:
            payload = pending["envelope"]["payload"]
            ctx.update(
                pending_event=None,
                applied_revision=payload["revision"],
                acked_hint=pending["hint"],
                original_paid_at=ctx.get("original_paid_at") or payload["financial"]["paid_at"],
                last_ack_digest=pending["digest"],
            )
            whatsapp_route.after_facts_ack(op, ctx, payload)
        op.ads_context = ctx
        op.status = (
            "blocked"
            if blocked
            else "succeeded"
            if (
                ack
                and ctx.get("acked_hint", 0) >= ctx.get("hint_generation", 0)
                and not whatsapp_route.needs_outbox_work(ctx)
            )
            else "prepared"
        )
        op.error_code = error
        op.completed_at = timezone.now() if ack else None
        op.save(update_fields=["ads_context", "status", "error_code", "completed_at", "updated_at"])
    return {
        "status": "blocked" if blocked else "succeeded" if op.status == "succeeded" else "pending",
        "code": error,
    }


def _finish_whatsapp(pk, lease, kind, result):
    with transaction.atomic():
        op = HostawayReservationOperation.objects.select_for_update().get(pk=pk)
        ctx = dict(op.ads_context)
        if ctx.get("lease") != lease:
            return {"status": "stale"}
        ctx.pop("lease", None)
        error = whatsapp_route.save_ack(op, ctx, kind, result)
        route = ctx[whatsapp_route.CONTEXT]
        route["failures"] = route.get("failures", 0) + 1 if error else 0
        stop = bool(error and (result in {"rejected", "suppressed"} or route["failures"] >= 8))
        done = bool(
            not error
            and not whatsapp_route.needs_outbox_work(ctx)
            and ctx["acked_hint"] >= ctx["hint_generation"]
        )
        op.status = "blocked" if stop else "succeeded" if done else "prepared"
        op.ads_context, op.error_code = ctx, error
        op.save(update_fields=["ads_context", "status", "error_code", "updated_at"])
    return {"status": "blocked" if stop else "succeeded" if done else "pending", "code": error}


def deliver_site_event(operation_id, *, client=None):
    if not settings.ADS_SITE_FACTS_ENABLED:
        return {"status": "disabled"}
    endpoint = settings.ADS_SITE_FACTS_URL
    if endpoint != ENDPOINT or urlsplit(endpoint).scheme != "https":
        return {"status": "not_ready"}
    lease = str(uuid.uuid4())
    with transaction.atomic():
        op = HostawayReservationOperation.objects.select_for_update().get(
            pk=operation_id, operation_type="business_metadata"
        )
        if op.status == "blocked":
            return {"status": "blocked", "code": op.error_code}
        if (
            op.status == "in_progress"
            and op.started_at
            and op.started_at > timezone.now() - timedelta(seconds=90)
        ):
            return {"status": "busy"}
        reservation = Reservation.objects.select_related("property", "booking_intent").get(
            pk=op.reservation_id
        )
        if not in_scope(reservation):
            return {"status": "blocked", "code": "site_facts_scope"}
        ctx = dict(op.ads_context)
        if ctx.get("pending"):
            # No general HA writer was deployed. An unexpected old pending PUT
            # must be reviewed rather than silently re-owned by this transport.
            return {"status": "blocked", "code": "site_facts_previous_transport_pending"}
        pending = ctx.get("pending_event")
        route_work = whatsapp_route.command(ctx) if not pending else None
        if not pending and not route_work:
            if ctx.get("acked_hint", 0) >= ctx.get("hint_generation", 1):
                return {"status": "succeeded"}
            # The sole historical case001 was revision1. The new event profile
            # begins above it; no production Source operation was ever enabled.
            revision = max(1, ctx.get("allocated_revision", 0), ctx.get("applied_revision", 0)) + 1
            try:
                payload = build_site_facts(reservation, pin=ctx["identity"], revision=revision)
                if ctx.get("original_paid_at") and payload["financial"]["paid_at"]:
                    payload["financial"]["paid_at"] = ctx["original_paid_at"]
                envelope = sign_facts(payload, signing_key(settings.SECRET_KEY))
            except (ValueError, KeyError, TypeError):
                op.status, op.error_code = "blocked", "site_facts_projection_requires_review"
                op.save(update_fields=["status", "error_code", "updated_at"])
                return {"status": "blocked", "code": op.error_code}
            pending = {
                "envelope": envelope,
                "digest": digest(payload),
                "hint": ctx.get("hint_generation", 1),
            }
            ctx.update(pending_event=pending, allocated_revision=revision)
        ctx["lease"] = lease
        op.ads_context, op.status, op.started_at = ctx, "in_progress", timezone.now()
        op.attempt_count += 1
        op.save(
            update_fields=["ads_context", "status", "started_at", "attempt_count", "updated_at"]
        )
    if route_work:
        kind, data = route_work
        result = whatsapp_route.transmit(kind, data, op.pk, lease)
        return _finish_whatsapp(op.pk, lease, kind, result)
    try:
        body = canonical(pending["envelope"]).encode()
        if len(body) > 16384:
            return _finish(op.pk, lease, error="site_facts_too_large", blocked=True)

        def send(active):
            response = active.post(
                endpoint, content=body, headers={"Content-Type": "application/json"}
            )
            if response.status_code != 200:
                return _finish(
                    op.pk,
                    lease,
                    error="site_facts_receiver_rejected"
                    if response.status_code < 500 and response.status_code != 429
                    else "site_facts_receiver_unavailable",
                    blocked=response.status_code < 500 and response.status_code != 429,
                )
            if len(response.content) > 4096:
                raise ValueError("site_facts_ack_unverified")
            ack = validate_ack(response.json(), pending)
            return _finish(op.pk, lease, ack=ack)

        if client is not None:
            return send(client)
        with httpx.Client(timeout=httpx.Timeout(10, connect=3), follow_redirects=False) as active:
            return send(active)
    except (httpx.HTTPError, ValueError, TypeError):
        return _finish(op.pk, lease, error="site_facts_ack_unknown")


def recover_site_events(*, after=None, limit=50):
    if not settings.ADS_SITE_FACTS_ENABLED:
        return {"queued": 0}
    rows = HostawayReservationOperation.objects.filter(
        operation_type="business_metadata",
        status__in=["prepared", "unknown", "in_progress"],
    ).order_by("pk")
    if after:
        rows = rows.filter(pk__gt=after)
    identities = list(rows.values_list("pk", flat=True)[:limit])
    for identity in identities:
        if not _wake(identity):
            raise ConnectionError("site_facts_recovery_publication_pending")
    return {
        "queued": len(identities),
        "after": str(identities[-1]) if len(identities) == limit else None,
    }
