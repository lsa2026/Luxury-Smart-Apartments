"""Resumable private register delivery on the existing worker/control row."""

import logging
import os
import re
import time
import uuid
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.integrations.hostaway.client import HostawayClient
from apps.integrations.hostaway.identifiers import normalize_guest_charge
from apps.reservations.models import Reservation

from .booking_register_payload import build_record, make_batch
from .booking_register_transport import RegisterRejectedError, RegisterTransportError, send_batch
from .hostaway_paid_reader import validate_source_envelope
from .paid_feed_models import CONTROL_KEY, PaidPurchaseControl
from .site_paid_purchase import RIYADH_LISTINGS

logger = logging.getLogger(__name__)
PAGE_SIZE = 20
RECONCILE_SECONDS = 3600
HOSTAWAY_PAGINATION = "default-after-id-1"


def rebuild_rejected_outbox(*, batch_id, digest, authority_ref, writer=None):
    """Operator-only repair after a source fix, never automatic or HTTP exposed.

    Requires a paused worker and an exact pending batch. Re-probe that same
    batch: only an explicit atomic constraint rejection permits a fresh source
    build. Success or unknown COMMIT retains it for ordinary exact replay.
    No history/dirty cursor, booking, financial row or source identity changes.
    """
    if settings.ADS_BOOKING_REGISTER_ENABLED:
        raise ValueError("register_repair_requires_pause")
    if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,180}", authority_ref):
        raise ValueError("register_repair_authority")
    lease = uuid.uuid4()
    with transaction.atomic():
        control = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
        if control.lease_until and control.lease_until > timezone.now():
            raise ValueError("register_repair_busy")
        payload = control.register_state.get("outbox", {}).get("payload", {})
        if payload.get("batch_id") != batch_id or payload.get("source_digest") != digest:
            raise ValueError("register_repair_batch_mismatch")
        control.lease, control.lease_until = lease, timezone.now() + timedelta(minutes=2)
        control.save(update_fields=["lease", "lease_until"])
    try:
        try:
            (writer or send_batch)(payload)
            return {"status": "retained_for_exact_replay"}
        except RegisterRejectedError as exc:
            if exc.rejection_code != "INGEST_CONSTRAINT_OR_TYPE_REJECTED":
                raise
        with transaction.atomic():
            control = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
            state = dict(control.register_state)
            current = state.get("outbox", {}).get("payload", {})
            if (
                control.lease != lease
                or current.get("batch_id") != batch_id
                or current.get("source_digest") != digest
            ):
                raise ValueError("register_repair_batch_mismatch")
            state.setdefault("rejected_batches", []).append(
                {
                    "batch_id": batch_id,
                    "source_digest": digest,
                    "reason": "INGEST_CONSTRAINT_OR_TYPE_REJECTED",
                    "authority_ref": authority_ref,
                    "rejected_at": timezone.now().isoformat(),
                }
            )
            for key in ("outbox", "retry_at"):
                state.pop(key, None)
            state.update(attempts=0, last_error="")
            control.register_state = state
            control.save(update_fields=["register_state"])
        return {"status": "source_rebuild_pending"}
    finally:
        PaidPurchaseControl.objects.filter(pk=CONTROL_KEY, lease=lease).update(
            lease=None, lease_until=None
        )


def _local_rows():
    return Reservation.objects.filter(
        Q(hostaway_listing_map_id__in=RIYADH_LISTINGS)
        | Q(property__hostaway_listing_map_id__in=RIYADH_LISTINGS)
    ).select_related("property", "booking_intent")


def _local_for(identity):
    rows = list(
        Reservation.objects.filter(hostaway_reservation_id=identity).select_related(
            "property", "booking_intent"
        )[:2]
    )
    if len(rows) > 1:
        raise ValueError("source_identity_mismatch")
    return rows[0] if rows else None


def read_booking_charges(client, identity, deadline):
    """Complete one booking, including refunds and split payments; no paid filter."""
    rows, seen, offset, expected = [], set(), 0, None
    while True:
        if time.monotonic() > deadline:
            raise ValueError("register_source_deadline")
        response = client._get_json(
            "/guestPayments/charges",
            params=[("reservationId", identity), ("limit", 100), ("offset", offset)],
        )
        if (
            not isinstance(response, dict)
            or response.get("status") != "success"
            or type(response.get("count")) is not int
        ):
            raise ValueError("charge_collection_incomplete")
        expected = response["count"] if expected is None else expected
        page = response.get("result")
        if (
            response["count"] != expected
            or expected < 0
            or not isinstance(page, list)
            or len(page) > 100
        ):
            raise ValueError("charge_collection_incomplete")
        if not page:
            if len(rows) != expected:
                raise ValueError("charge_collection_incomplete")
            return rows
        for raw in page:
            value = normalize_guest_charge(raw, reservation_id=identity)
            if value["id"] in seen:
                raise ValueError("charge_collection_incomplete")
            seen.add(value["id"])
            rows.append(value)
        offset += len(page)
        if len(rows) > expected:
            raise ValueError("charge_collection_incomplete")


def _record(local, client, revision, deadline):
    if local.hostaway_reservation_id:
        identity = local.hostaway_reservation_id
        document = client.get_paid_source_document(identity)
        validate_source_envelope(document, identity)
        if _local_for(identity).pk != local.pk:
            raise ValueError("source_identity_mismatch")
        charges = read_booking_charges(client, identity, deadline)
        return build_record(local=local, document=document, charges=charges, revision=revision)
    return build_record(local=local, revision=revision)


def _deleted_record(identity, evidence, revision):
    local = SimpleNamespace(
        pk=identity,
        hostaway_reservation_id=evidence.get("hostaway"),
        hostaway_listing_map_id=evidence["listing"],
        property=SimpleNamespace(hostaway_listing_map_id=evidence["listing"]),
        total_price=None,
        currency="",
        normalized_status="unknown",
        source_type="unknown",
        booking_intent_id=None,
        booking_intent=None,
        is_test=bool(evidence.get("is_test")),
        updated_at=timezone.now(),
    )
    if evidence.get("is_extension"):
        local.stay_extension = True
    record = build_record(local=local, revision=revision)
    record["booking"]["eligibility_reasons"] = ["source_financial_incomplete"]
    return record


def _next_batch(state, client, revision, deadline):
    dirty = sorted(state.get("dirty", {}).items(), key=lambda pair: pair[1])[:PAGE_SIZE]
    if dirty:
        versions, records = dict(dirty), []
        rows = {str(row.pk): row for row in _local_rows().filter(pk__in=versions)}
        for identity in versions:
            if identity in rows:
                records.append(_record(rows[identity], client, revision, deadline))
            elif identity in state.get("deleted", {}):
                records.append(_deleted_record(identity, state["deleted"][identity], revision))
        return records, {"dirty_done": versions}
    history = dict(state.get("history", {}))
    if history.get("complete"):
        finished = timezone.datetime.fromisoformat(history["finished_at"])
        if (timezone.now() - finished).total_seconds() < RECONCILE_SECONDS:
            return [], {"idle": True}
        history = {}
    if not history.get("site_complete"):
        rows = _local_rows().order_by("created_at", "pk")
        if history.get("site_after"):
            at, identity = history["site_after"]
            rows = rows.filter(Q(created_at__gt=at) | Q(created_at=at, pk__gt=identity))
        selected = list(rows[:PAGE_SIZE])
        if selected:
            records = [_record(row, client, revision, deadline) for row in selected]
            history["site_after"] = [selected[-1].created_at.isoformat(), str(selected[-1].pk)]
            return records, {"history": history}
        history["site_complete"] = True
        return [], {"history": history}
    if history.get("hostaway_pagination") != HOSTAWAY_PAGINATION:
        # Live Hostaway rejects afterId with an explicit sortOrder (HTTP403).
        # Revisit remote history in its supported default order. This only
        # resets the technical remote cursor, never identities or pending RPCs.
        history.update(hostaway_pagination=HOSTAWAY_PAGINATION, listing_index=0)
        for key in ("after_id", "seen", "expected"):
            history.pop(key, None)
        return [], {"history": history}
    index = history.get("listing_index", 0)
    listings = sorted(RIYADH_LISTINGS)
    if index >= len(listings):
        history.update(complete=True, finished_at=timezone.now().isoformat())
        history.pop("seen", None)
        return [], {"history": history}
    listing = listings[index]
    params = [
        ("listingId", listing),
        ("channelId", 2000),
        ("limit", PAGE_SIZE),
        ("includeResources", 1),
    ]
    if history.get("after_id"):
        params.append(("afterId", history["after_id"]))
    response = client._get_json("/reservations", params=params)
    if (
        not isinstance(response, dict)
        or response.get("status") != "success"
        or type(response.get("count")) is not int
    ):
        raise ValueError("register_source_incomplete")
    page, count, seen = response.get("result"), response["count"], history.get("seen", [])
    if not isinstance(page, list) or len(page) > PAGE_SIZE or count < 0:
        raise ValueError("register_source_incomplete")
    if history.get("expected", count) != count:
        # A changing remote collection is retried, never declared complete.
        for key in ("after_id", "seen", "expected"):
            history.pop(key, None)
        return [], {"history": history}
    if not page:
        if len(seen) != count:
            raise ValueError("register_source_incomplete")
        history["listing_index"] = index + 1
        for key in ("after_id", "seen", "expected"):
            history.pop(key, None)
        return [], {"history": history}
    records = []
    for source in page:
        if not isinstance(source, dict):
            raise ValueError("source_identity_mismatch")
        identity = source.get("id", source.get("hostawayReservationId"))
        if (
            isinstance(identity, bool)
            or not str(identity).isascii()
            or not str(identity).isdecimal()
        ):
            raise ValueError("source_identity_mismatch")
        identity = int(identity)
        document = {"status": "success", "result": source}
        validate_source_envelope(document, identity)
        if int(source["listingMapId"]) != listing or str(source.get("channelId")) != "2000":
            raise ValueError("source_scope_mismatch")
        if identity in seen:
            for key in ("after_id", "seen", "expected"):
                history.pop(key, None)
            return [], {"history": history}
        seen.append(identity)
        charges = read_booking_charges(client, identity, deadline)
        records.append(
            build_record(
                local=_local_for(identity), document=document, charges=charges, revision=revision
            )
        )
    if len(seen) > count:
        raise ValueError("register_source_incomplete")
    history.update(after_id=seen[-1], expected=count, seen=seen)
    return records, {"history": history}


def _apply_progress(state, progress):
    if "history" in progress:
        state["history"] = progress["history"]
    for identity, version in progress.get("dirty_done", {}).items():
        if state.get("dirty", {}).get(identity) == version:
            state["dirty"].pop(identity)
            state.get("deleted", {}).pop(identity, None)


def _run(lease, client, writer, revision, deadline, max_batches):
    completed = registered = 0
    for _ in range(max_batches):
        if time.monotonic() > deadline:
            break
        control = PaidPurchaseControl.objects.get(pk=CONTROL_KEY)
        if control.lease != lease:
            return {"status": "stale"}
        state = deepcopy(control.register_state)
        pending = state.get("outbox")
        if not pending:
            records, progress = _next_batch(state, client, revision, deadline)
            if progress.get("idle"):
                break
            pending = (
                {"payload": make_batch(records, revision), "progress": progress}
                if records
                else None
            )
            with transaction.atomic():
                current = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
                if current.lease != lease:
                    return {"status": "stale"}
                live_state = dict(current.register_state)
                if pending:
                    live_state["outbox"] = pending
                else:
                    _apply_progress(live_state, progress)
                current.register_state = live_state
                current.save(update_fields=["register_state"])
            if not pending:
                continue
        payload = pending["payload"]
        ack = writer(payload)
        # Also validate injected adapters; a non-ACK cannot advance a cursor.
        from .booking_register_transport import validate_ack

        validate_ack(ack, payload)
        with transaction.atomic():
            current = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
            if current.lease != lease:
                return {"status": "stale"}
            live_state = dict(current.register_state)
            if (
                live_state.get("outbox", {}).get("payload", {}).get("batch_id")
                != payload["batch_id"]
            ):
                raise ValueError("register_outbox_changed")
            _apply_progress(live_state, pending["progress"])
            live_state.pop("outbox", None)
            live_state.pop("retry_at", None)
            live_state["attempts"] = 0
            live_state["last_error"] = ""
            live_state["last_ack_at"] = timezone.now().isoformat()
            live_state["registered_count"] = (
                live_state.get("registered_count", 0) + ack["processed_count"]
            )
            current.register_state = live_state
            current.save(update_fields=["register_state"])
        completed += 1
        registered += ack["processed_count"]
    return {"status": "complete", "batches": completed, "registered": registered}


def sync_booking_register(*, client=None, writer=None, revision=None, max_batches=5):
    if not settings.ADS_BOOKING_REGISTER_ENABLED:
        return {"status": "disabled"}
    if writer is None and not (
        settings.ADS_BOOKING_REGISTER_CREDENTIAL or settings.ADS_BOOKING_REGISTER_PASSWORD
    ):
        return {"status": "unconfigured"}
    revision = revision or os.environ.get("RENDER_GIT_COMMIT", "")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        return {"status": "source_revision_missing"}
    now, lease = timezone.now(), uuid.uuid4()
    with transaction.atomic():
        PaidPurchaseControl.objects.get_or_create(pk=CONTROL_KEY)
        control = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
        if control.lease_until and control.lease_until > now:
            return {"status": "busy"}
        if (
            control.register_state.get("retry_at")
            and timezone.datetime.fromisoformat(control.register_state["retry_at"]) > now
        ):
            return {"status": "retry_wait"}
        control.lease, control.lease_until = lease, now + timedelta(minutes=12)
        control.save(update_fields=["lease", "lease_until"])
    try:
        deadline = time.monotonic() + 480
        if client is not None:
            return _run(lease, client, writer or send_batch, revision, deadline, max_batches)
        with HostawayClient(max_get_attempts=1, timeout=5) as live:
            return _run(lease, live, writer or send_batch, revision, deadline, max_batches)
    except Exception as exc:
        known = {
            "register_source_deadline",
            "charge_collection_incomplete",
            "register_source_incomplete",
            "source_identity_mismatch",
            "source_scope_mismatch",
            "register_outbox_changed",
        }
        code = (
            str(exc)
            if type(exc) is ValueError and str(exc) in known
            else str(exc)
            if isinstance(exc, RegisterTransportError)
            else "register_source_unavailable"
        )
        with transaction.atomic():
            control = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
            if control.lease == lease:
                state = dict(control.register_state)
                attempts = state.get("attempts", 0) + 1
                state.update(
                    attempts=attempts,
                    last_error=code,
                    retry_at=(
                        timezone.now() + timedelta(seconds=min(60 * 2 ** min(attempts - 1, 4), 900))
                    ).isoformat(),
                )
                control.register_state = state
                control.save(update_fields=["register_state"])
        logger.warning("booking_register_deferred code=%s", code)
        return {"status": "deferred", "code": code}
    finally:
        PaidPurchaseControl.objects.filter(pk=CONTROL_KEY, lease=lease).update(
            lease=None, lease_until=None
        )
