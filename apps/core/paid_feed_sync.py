"""Bounded daily source snapshot on the existing Site worker/database only."""

import os
import re
import uuid
from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.integrations.hostaway.client import HostawayClient
from apps.reservations.models import BookingIntent, Reservation

from .hostaway_paid_source import RIYADH_LISTINGS
from .paid_feed_models import (
    CONTROL_KEY,
    PaidPurchaseBatch,
    PaidPurchaseCandidate,
    PaidPurchaseControl,
)
from .site_paid_purchase import digest, evaluate_site_purchase

MAX_ROWS = 100


def sync_site_paid_source(*, client=None, source_revision=None):
    if not settings.ADS_PAID_SOURCE_SYNC_ENABLED:
        return {"status": "disabled"}
    revision = source_revision or os.environ.get("RENDER_GIT_COMMIT", "")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        return {"status": "source_revision_missing"}
    now = timezone.now()
    lease = uuid.uuid4()
    with transaction.atomic():
        PaidPurchaseControl.objects.get_or_create(key=CONTROL_KEY)
        control = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
        if control.lease_until and control.lease_until > now:
            return {"status": "busy"}
        prior_batch = control.current_batch
        if prior_batch and timezone.localdate(prior_batch.observed_at) == timezone.localdate(now):
            return {"status": "already_current"}
        control.lease = lease
        control.lease_until = now + timedelta(minutes=12)
        control.last_attempt_at = now
        control.last_error_code = ""
        control.save(update_fields=["lease", "lease_until", "last_attempt_at", "last_error_code"])
    try:
        old = {c.reservation_id: c for c in prior_batch.candidates.all()} if prior_batch else {}
        reservations = list(
            Reservation.objects.filter(
                Q(hostaway_listing_map_id__in=RIYADH_LISTINGS)
                | Q(property__hostaway_listing_map_id__in=RIYADH_LISTINGS)
                | Q(pk__in=old),
            )
            .filter(hostaway_reservation_id__isnull=False)
            .filter(
                Q(booking_intent__payment_attempts__verified_at__isnull=False)
                | Q(offline_payment_receipt__isnull=False)
                | Q(pk__in=old),
            )
            .distinct()
            .order_by("pk")[: MAX_ROWS + 1]
        )
        if len(reservations) > MAX_ROWS:
            raise ValueError("source_batch_limit")
        documents = []
        if client is None:
            with HostawayClient(max_get_attempts=1, timeout=5) as live:
                for reservation in reservations:
                    documents.append(
                        (
                            reservation.pk,
                            live.get_reservation_invoice_data(reservation.hostaway_reservation_id),
                            live.get_guest_charges(reservation.hostaway_reservation_id),
                        )
                    )
        else:
            for reservation in reservations:
                documents.append(
                    (
                        reservation.pk,
                        client.get_reservation_invoice_data(reservation.hostaway_reservation_id),
                        client.get_guest_charges(reservation.hostaway_reservation_id),
                    )
                )
        with transaction.atomic():
            control = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
            if control.lease != lease:
                return {"status": "stale"}
            rows = []
            for reservation_id, document, charges in documents:
                current = (
                    Reservation.objects.select_for_update(of=("self",))
                    .select_related("property")
                    .get(pk=reservation_id)
                )
                if current.booking_intent_id:
                    current.booking_intent = BookingIntent.objects.select_for_update().get(
                        pk=current.booking_intent_id
                    )
                rows.append(
                    evaluate_site_purchase(
                        current, document, charges, previous=old.get(reservation_id), lock=True
                    )
                )
            summary = {
                "financial_verified": sum(row["financial_verified"] for row in rows),
                "matching_contact_present": sum(
                    bool(row["email_sha256"] or row["phone_sha256"]) for row in rows
                ),
                "consent_known": sum(row["ad_user_data"] != "unknown" for row in rows),
                "withheld_reasons": dict(
                    Counter(reason for row in rows for reason in row["withheld_reasons"])
                ),
            }
            batch = PaidPurchaseBatch.objects.create(
                observed_at=now,
                source_revision=revision,
                checksum=digest(
                    [{k: v for k, v in row.items() if k != "reservation"} for row in rows]
                ),
                candidate_count=len(rows),
                summary=summary,
            )
            PaidPurchaseCandidate.objects.bulk_create(
                [PaidPurchaseCandidate(batch=batch, **row) for row in rows]
            )
            control.current_batch = batch
            control.lease = None
            control.lease_until = None
            control.last_error_code = ""
            control.save(update_fields=["current_batch", "lease", "lease_until", "last_error_code"])
        return {
            "status": "complete",
            "batch_id": str(batch.pk),
            "candidate_count": len(rows),
            "summary": summary,
        }
    except Exception as exc:
        code = (
            str(exc)
            if type(exc) is ValueError
            and str(exc)
            in {"source_batch_limit", "source_identity_mismatch", "charge_identity_mismatch"}
            else "source_read_or_validation_failed"
        )
        PaidPurchaseControl.objects.filter(pk=CONTROL_KEY, lease=lease).update(
            lease=None, lease_until=None, last_error_code=code
        )
        return {"status": "failed", "code": code}
