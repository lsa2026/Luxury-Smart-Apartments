"""Event-driven ordinary business metadata -> one private Hostaway field.

No Supabase call, Ads collector, charge, guest send or periodic task. Closed until
the owned field and its non-destructive partial update have been verified.
"""

import hashlib
import json
import logging
import time
import uuid
from contextlib import nullcontext
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.integrations.hostaway.client import HostawayClient
from apps.payments.models import OfflinePaymentReceipt, PaymentAttempt
from apps.reservations.models import HostawayReservationOperation, Reservation

from .booking_register_payload import decimal_text
from .booking_register_sync import read_booking_charges
from .direct_ads_business_facts import VERSION, sign_facts, signing_key, verify_facts
from .hostaway_paid_purchase import evaluate_source_record, paid_charge_summary
from .hostaway_purchase_identity import in_scope, metadata_operation_locked, stored_pin

logger = logging.getLogger(__name__)
FIELD_NAME = "lsa_ads_business_facts_v1"


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def non_owned_hash(document, field_id):
    values = {
        k: v
        for k, v in document["result"].items()
        if k
        not in {
            "updatedOn",
            "latestActivityOn",
            "modifiedOn",
            "customFieldValues",
        }
    }
    values["customFieldValues"] = sorted(
        [
            item
            for item in document["result"].get("customFieldValues", [])
            if str(item.get("customFieldId")) != str(field_id)
        ],
        key=lambda item: str(item.get("customFieldId")),
    )
    return digest(values)


def queue_business_metadata(identities):
    if not settings.HOSTAWAY_BUSINESS_METADATA_ENABLED:
        return
    for identity in identities:
        try:
            with transaction.atomic():
                reservation = (
                    Reservation.objects.select_for_update(of=("self",))
                    .select_related("property")
                    .get(
                        pk=identity,
                    )
                )
                if not reservation.hostaway_reservation_id or not in_scope(reservation):
                    continue
                operation = metadata_operation_locked(reservation)
                ctx = dict(operation.ads_context)
                ctx["hint_generation"] = ctx.get("hint_generation", 0) + 1
                operation.ads_context = ctx
                if operation.status == "succeeded":
                    operation.status = "prepared"
                operation.save(update_fields=["ads_context", "status", "updated_at"])
                from apps.reservations.tasks import publish_hostaway_business_metadata

                transaction.on_commit(
                    lambda pk=str(operation.pk): publish_hostaway_business_metadata.delay(pk),
                    robust=True,
                )
        except Exception:
            logger.warning("hostaway_business_metadata_hint_deferred")


def _field_ready(client, field_id):
    payload = client._get_json("/reservations/customFields", params=[])
    fields = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(fields, list):
        raise ValueError("business_metadata_definition_unverified")
    matches = [f for f in fields if str(f.get("id")) == str(field_id)]
    if len(matches) != 1 or not (
        matches[0].get("name") == FIELD_NAME
        and matches[0].get("objectType") == "reservation"
        and matches[0].get("type") == "textarea"
        and matches[0].get("isPublic") in (False, 0)
    ):
        raise ValueError("business_metadata_definition_unverified")


def _read(client, identity):
    return client._get_json(f"/reservations/{identity}", params=[("includeResources", 1)])


def _remote(document, field_id, public):
    fields = document.get("result", {}).get("customFieldValues", [])
    if not isinstance(fields, list):
        raise ValueError("business_metadata_value_unverified")
    owned = [f for f in fields if str(f.get("customFieldId")) == str(field_id) and f.get("value")]
    if len(owned) > 1:
        raise ValueError("business_metadata_value_conflict")
    if not owned:
        return None
    envelope = json.loads(owned[0]["value"])
    verify_facts(envelope, public)
    return envelope


def _semantic(payload):
    return digest({k: v for k, v in payload.items() if k not in {"revision", "observed_at"}})


def _facts(reservation, document, client, pin):
    charges = read_booking_charges(
        client, reservation.hostaway_reservation_id, time.monotonic() + 30
    )
    candidate = evaluate_source_record(
        reservation.hostaway_reservation_id,
        document,
        charges,
        reservation=reservation,
    )
    payment = paid_charge_summary(charges, document["result"].get("currency") or "")
    basis = candidate.get("payment_basis")
    if basis in {"site_hyperpay_verified_at", "owner_recorded_received_at"}:
        payment.update(
            paid_total=candidate.get("conversion_value"), paid_at=candidate.get("conversion_time")
        )
        if candidate["financial_verified"]:
            payment["refunded_total"] = 0
    ext = getattr(reservation, "stay_extension", None)
    reasons = candidate["withheld_reasons"]
    absent_only = bool(
        not charges
        and not OfflinePaymentReceipt.objects.filter(reservation=reservation).exists()
        and not PaymentAttempt.objects.filter(booking_intent_id=reservation.booking_intent_id)
        .exclude(status__in=["failed", "cancelled", "expired"])
        .exists()
        and set(reasons) <= {"no_verified_site_payment", "full_original_capture_not_verified"}
    )
    return {
        "contract_version": VERSION,
        "hostaway_id": str(reservation.hostaway_reservation_id),
        "site_alias": pin["site_alias"],
        "order_id": pin["order_id"],
        "revision": 1,
        "listing_map_id": int(document["result"]["listingMapId"]),
        "is_test": bool(reservation.is_test or document["result"].get("isTest") in (True, 1, "1")),
        "denied": candidate.get("ad_user_data") == "denied" or "attribution_revoked" in reasons,
        "extension": {
            "kind": "independent_child"
            if ext
            else "same_booking_change"
            if reservation.modification_requests.filter(status="completed").exists()
            else "none",
            "parent_hostaway_id": str(ext.previous_hostaway_reservation_id) if ext else None,
        },
        "financial": {
            "state": "verified"
            if candidate["financial_verified"]
            else "refunded"
            if "refund_observed" in reasons
            else "unknown"
            if absent_only
            else "unresolved",
            "booking_total": decimal_text(reservation.total_price),
            "paid_total": decimal_text(payment["paid_total"]),
            "refunded_total": decimal_text(payment["refunded_total"]),
            "currency": candidate.get("currency_code") or None,
            "paid_at": payment["paid_at"].isoformat() if payment["paid_at"] else None,
            "basis": "site_verified"
            if basis == "site_hyperpay_verified_at"
            else "site_offline_received"
            if basis == "owner_recorded_received_at"
            else "hostaway_paid_registration_utc"
            if payment["paid_at"]
            else "unknown",
            "authority_ref": "site01-booking-register-source-1",
            "evidence_ref": candidate["source_digest"],
        },
        "observed_at": timezone.now().isoformat(),
    }


def _finish(pk, lease, updates, *, status="succeeded", error="", sent_hint=None):
    with transaction.atomic():
        op = HostawayReservationOperation.objects.select_for_update().get(pk=pk)
        ctx = dict(op.ads_context)
        if ctx.get("lease") != lease:
            return {"status": "stale"}
        ctx.update(updates)
        ctx.pop("lease", None)
        if sent_hint is not None and ctx.get("hint_generation", 0) > sent_hint:
            status = "prepared"
        op.ads_context = ctx
        op.status, op.error_code, op.completed_at = status, error, timezone.now()
        op.save(update_fields=["ads_context", "status", "error_code", "completed_at", "updated_at"])
    return {"status": "pending" if status == "prepared" else status, "code": error}


def deliver_business_metadata(operation_id, *, client=None):
    if not settings.HOSTAWAY_BUSINESS_METADATA_ENABLED:
        return {"status": "disabled"}
    field_id = settings.HOSTAWAY_BUSINESS_METADATA_FIELD_ID
    if not settings.HOSTAWAY_BUSINESS_METADATA_MERGE_VERIFIED or field_id <= 0:
        return {"status": "not_ready"}
    lease = str(uuid.uuid4())
    with transaction.atomic():
        op = HostawayReservationOperation.objects.select_for_update().get(
            pk=operation_id,
            operation_type="business_metadata",
        )
        if (
            op.status == "in_progress"
            and op.started_at
            and op.started_at > timezone.now() - timedelta(minutes=2)
        ):
            return {"status": "busy"}
        ctx = dict(op.ads_context)
        ctx["lease"] = lease
        op.ads_context, op.status, op.started_at = ctx, "in_progress", timezone.now()
        op.save(update_fields=["ads_context", "status", "started_at", "updated_at"])
        hint = ctx.get("hint_generation", 0)
    attempted = False
    try:
        reservation = Reservation.objects.select_related("property", "booking_intent").get(
            pk=op.reservation_id
        )
        if not reservation.hostaway_reservation_id or not in_scope(reservation):
            raise ValueError("business_metadata_scope")
        pin = stored_pin(reservation)
        if not pin:
            raise ValueError("business_metadata_identity_missing")
        key = signing_key(settings.SECRET_KEY)
        from cryptography.hazmat.primitives import serialization

        public = key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        with nullcontext(client) if client is not None else HostawayClient() as active:
            _field_ready(active, field_id)
            doc = _read(active, reservation.hostaway_reservation_id)
            current = _facts(reservation, doc, active, pin)
            remote = _remote(doc, field_id, public)
            if remote and any(
                remote["payload"][k] != current[k]
                for k in (
                    "hostaway_id",
                    "site_alias",
                    "order_id",
                    "listing_map_id",
                )
            ):
                raise ValueError("business_metadata_binding_conflict")
            pending = ctx.get("pending")
            if pending:
                if remote and digest(remote) == digest(pending["envelope"]):
                    if non_owned_hash(doc, field_id) != pending["non_owned_hash"]:
                        return _finish(
                            op.pk,
                            lease,
                            {},
                            status="blocked",
                            error="business_metadata_non_owned_changed",
                        )
                    return _finish(
                        op.pk,
                        lease,
                        {
                            "pending": None,
                            "applied_revision": remote["payload"]["revision"],
                            "semantic_digest": _semantic(remote["payload"]),
                            "original_paid_at": ctx.get("original_paid_at")
                            or remote["payload"]["financial"]["paid_at"],
                        },
                        sent_hint=pending["hint"],
                    )
                # A missing/different value cannot prove a timed-out write failed.
                return _finish(
                    op.pk, lease, {}, status="unknown", error="business_metadata_readback_pending"
                )
            original_at = ctx.get("original_paid_at") or (
                remote["payload"]["financial"]["paid_at"] if remote else None
            )
            if original_at:
                current["financial"]["paid_at"] = original_at
            semantic = _semantic(current)
            if remote and semantic == _semantic(remote["payload"]):
                return _finish(
                    op.pk,
                    lease,
                    {
                        "semantic_digest": semantic,
                        "applied_revision": remote["payload"]["revision"],
                        "original_paid_at": original_at,
                    },
                    sent_hint=hint,
                )
            current["revision"] = (
                max(ctx.get("applied_revision", 0), remote["payload"]["revision"] if remote else 0)
                + 1
            )
            envelope = sign_facts(current, key)
            value = canonical(envelope)
            if len(value.encode()) > 8192:
                raise ValueError("business_metadata_too_large")
            before = non_owned_hash(doc, field_id)
            if any(
                str(item.get("customFieldId")) != str(field_id)
                for item in doc["result"].get("customFieldValues", [])
            ):
                # The one approved real case had zero foreign values. No
                # nonempty-array merge guarantee has been established.
                raise ValueError("business_metadata_foreign_fields_unverified")
            with transaction.atomic():
                locked = HostawayReservationOperation.objects.select_for_update().get(pk=op.pk)
                live = dict(locked.ads_context)
                if live.get("lease") != lease or live.get("hint_generation", 0) != hint:
                    return _finish(op.pk, lease, {}, status="prepared")
                live["pending"] = {"envelope": envelope, "hint": hint, "non_owned_hash": before}
                locked.ads_context, locked.request_fingerprint = live, digest(envelope)
                locked.attempt_count += 1
                locked.save(
                    update_fields=[
                        "ads_context",
                        "request_fingerprint",
                        "attempt_count",
                        "updated_at",
                    ]
                )
            attempted = True
            active._put_json(
                f"/reservations/{reservation.hostaway_reservation_id}",
                json_body={
                    "customFieldValues": [{"customFieldId": field_id, "value": value}],
                },
            )
            after = _read(active, reservation.hostaway_reservation_id)
            saved = _remote(after, field_id, public)
            if saved is None or digest(saved) != digest(envelope):
                raise ValueError("business_metadata_readback_pending")
            if non_owned_hash(after, field_id) != before:
                raise ValueError("business_metadata_non_owned_changed")
            return _finish(
                op.pk,
                lease,
                {
                    "pending": None,
                    "semantic_digest": semantic,
                    "applied_revision": current["revision"],
                    "original_paid_at": original_at or current["financial"]["paid_at"],
                },
                sent_hint=hint,
            )
    except Exception as exc:
        code = (
            str(exc)
            if isinstance(exc, ValueError) and str(exc).startswith("business_metadata_")
            else "business_metadata_unavailable"
        )
        return _finish(op.pk, lease, {}, status="unknown" if attempted else "blocked", error=code)
