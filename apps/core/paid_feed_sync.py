"""Bounded daily source snapshot on the existing Site worker/database only."""

import os
import re
import time
import uuid
from collections import Counter, defaultdict
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.integrations.hostaway.client import HostawayClient
from apps.reservations.models import Reservation

from .hostaway_paid_purchase import apply_release_policy, evaluate_source_record
from .hostaway_paid_reader import read_riyadh_charges
from .paid_feed_models import (
    CONTROL_KEY,
    PaidPurchaseBatch,
    PaidPurchaseCandidate,
    PaidPurchaseControl,
)
from .paid_source_identity import canonical_purchase_fence, freeze_source_identity
from .site_paid_purchase import RIYADH_LISTINGS, digest

MAX_ROWS = 500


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
        old = {c.source_record_id: c for c in prior_batch.candidates.all()} if prior_batch else {}
        # Keep technical locators privately so removed charges/cancellations are
        # rechecked; no synthetic Reservation is made for Hostaway-only records.
        prior_ids = {c.hostaway_reservation_id for c in old.values() if c.hostaway_reservation_id}
        site_ids = set(
            Reservation.objects.filter(
                Q(hostaway_listing_map_id__in=RIYADH_LISTINGS)
                | Q(property__hostaway_listing_map_id__in=RIYADH_LISTINGS),
                hostaway_reservation_id__isnull=False,
            )
            .filter(
                Q(booking_intent__payment_attempts__verified_at__isnull=False)
                | Q(offline_payment_receipt__isnull=False)
            )
            .values_list("hostaway_reservation_id", flat=True)
        )

        def collect(live):
            deadline = time.monotonic() + 480
            charges = read_riyadh_charges(live)
            grouped = defaultdict(list)
            for charge in charges:
                value = str(charge["reservationId"])
                if not value.isascii() or not value.isdecimal() or int(value) <= 0:
                    raise ValueError("charge_identity_mismatch")
                grouped[int(value)].append(charge)
            identities = sorted(set(grouped) | prior_ids | site_ids)
            if len(identities) > MAX_ROWS:
                raise ValueError("source_batch_limit")
            documents = []
            for identity in identities:
                if time.monotonic() >= deadline:
                    raise ValueError("source_batch_limit")
                documents.append(
                    (identity, live.get_paid_source_document(identity), grouped[identity])
                )
            return documents

        if client is None:
            with HostawayClient(max_get_attempts=1, timeout=5) as live:
                documents = collect(live)
        else:
            documents = collect(client)
        with transaction.atomic():
            control = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
            if control.lease != lease:
                return {"status": "stale"}
            rows = []
            for identity, document, charges in documents:
                with canonical_purchase_fence(identity) as key:
                    matches = list(
                        Reservation.objects.filter(hostaway_reservation_id=identity).select_related(
                            "property", "booking_intent"
                        )[:2]
                    )
                    if len(matches) > 1:
                        raise ValueError("source_identity_mismatch")
                    # Nonlocking measurement reads avoid lock-order cycles with
                    # financial callbacks; only the canonical identity is fenced.
                    row = evaluate_source_record(
                        identity,
                        document,
                        charges,
                        reservation=matches[0] if matches else None,
                        previous=old.get(key),
                    )
                    apply_release_policy(row, control)
                    freeze_source_identity(row, control)
                    # Store the private Hostaway locator, not a live financial
                    # row FK. FK validation could wait on a payment's FOR UPDATE
                    # while that payment waits on this canonical fence.
                    row["reservation"] = None
                    row["source_digest"] = digest(
                        {
                            k: v
                            for k, v in row.items()
                            if k not in {"reservation", "hostaway_reservation_id"}
                            and not k.startswith("_")
                        }
                    )
                    rows.append(row)
            summary = summarize_rows(rows)
            for row in rows:
                for private in [key for key in row if key.startswith("_")]:
                    row.pop(private)
            batch = PaidPurchaseBatch.objects.create(
                observed_at=now,
                source_revision=revision,
                checksum=digest(
                    [
                        {
                            k: v
                            for k, v in row.items()
                            if k not in {"reservation", "hostaway_reservation_id"}
                            and not k.startswith("_")
                        }
                        for row in rows
                    ]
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
            in {
                "source_batch_limit",
                "source_identity_mismatch",
                "charge_identity_mismatch",
                "source_scope_mismatch",
                "charge_collection_incomplete",
                "charge_listing_scope_mismatch",
            }
            else "source_read_or_validation_failed"
        )
        PaidPurchaseControl.objects.filter(pk=CONTROL_KEY, lease=lease).update(
            lease=None, lease_until=None, last_error_code=code
        )
        return {"status": "failed", "code": code}


def summarize_rows(rows):
    direct = [row for row in rows if row.get("_direct_hostaway_only")]

    def counters(group):
        return {
            "count": len(group),
            "financial_verified": sum(row["financial_verified"] for row in group),
            "matching_contact_present": sum(
                bool(row["email_sha256"] or row["phone_sha256"]) for row in group
            ),
            "financial_value_valid": sum(row.get("_financial_value_valid", False) for row in group),
            "currency_valid": sum(row.get("_currency_valid", False) for row in group),
            "purchase_candidates": sum(row["record_state"] == "purchase" for row in group),
            "state_counts": dict(Counter(row["record_state"] for row in group)),
            "withheld_reasons": dict(
                Counter(reason for row in group for reason in row["withheld_reasons"])
            ),
        }

    summary = counters(rows)
    summary["consent_known"] = sum(row["ad_user_data"] != "unknown" for row in rows)
    summary["direct_hostaway_only"] = counters(direct)
    return summary
