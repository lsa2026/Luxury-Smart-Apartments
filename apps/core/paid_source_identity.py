"""Shared short DB fence between the existing browser sender and paid feed.

No receipt, financial event, booking, capability or provider request is created.
"""

import logging
import threading
from contextlib import contextmanager

from django.db import connection, transaction
from django.utils.crypto import salted_hmac

from .paid_feed_models import PaidPurchaseIdentity

logger = logging.getLogger(__name__)
_fallback = threading.RLock()


def source_record_key(hostaway_id):
    value = str(hostaway_id)
    if (
        isinstance(hostaway_id, bool)
        or not value.isascii()
        or not value.isdecimal()
        or int(value) <= 0
    ):
        raise ValueError("invalid_hostaway_identity")
    return salted_hmac(
        "ads-hostaway-private-source.v1", str(int(value)), algorithm="sha256"
    ).hexdigest()


@contextmanager
def canonical_purchase_fence(hostaway_id):
    key = source_record_key(hostaway_id)
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    ["ads-paid-identity:" + key],
                )
            yield key
        else:
            with _fallback:
                yield key


def website_identity_allowed(key, expected_order):
    """Must be called inside canonical_purchase_fence through receipt creation."""
    identity = PaidPurchaseIdentity.objects.filter(pk=key).first()
    allowed = identity is None or (
        identity.owner == "website" and identity.order_id == expected_order
    )
    if not allowed:
        # No customer/hash/booking identifier in logs; payment success is unchanged.
        logger.info("purchase_measurement_withheld code=canonical_source_identity_owned")
    return allowed


def freeze_source_identity(row, control):
    """Inside source atomic commit. No publication ownership before release."""
    with canonical_purchase_fence(row.pop("_hostaway_id")) as key:
        owner = row.pop("_identity_owner", "feed")
        retain_order = row.pop("_retain_order_id", False)
        if key != row["source_record_id"]:
            raise ValueError("source_identity_mismatch")
        prior = PaidPurchaseIdentity.objects.filter(pk=key).first()
        if prior:
            if prior.order_id != row["order_id"]:
                row["order_id"] = prior.order_id
                if row["record_state"] not in {"retraction_pending", "restatement_pending"}:
                    row["record_state"] = "restatement_pending"
                row["withheld_reasons"] = sorted(
                    set(row["withheld_reasons"] + ["identity_transition_requires_review"])
                )
            return
        if not (
            row["record_state"] == "purchase"
            and row["financial_verified"]
            and control.export_enabled
            and control.activation_start_at
            and control.data_use_authority_ref
            and row["conversion_time"] >= control.activation_start_at
            and row["ad_user_data"] == "granted"
        ):
            # Website keys already belong to its unchanged sender. A Hostaway-only
            # proposed key is not frozen/stored before publication ownership exists.
            if (
                owner == "feed"
                and not retain_order
                and row["record_state"]
                not in {
                    "retraction_pending",
                    "restatement_pending",
                }
            ):
                row["order_id"] = ""
            if row["record_state"] == "purchase" and owner == "feed":
                row["record_state"] = "withheld"
                row["withheld_reasons"] = sorted(
                    set(row["withheld_reasons"] + ["publication_not_authorized"])
                )
            return
        PaidPurchaseIdentity.objects.create(
            source_record_id=key,
            order_id=row["order_id"],
            owner=owner,
            source_basis=row["payment_basis"],
            policy_reference=control.data_use_authority_ref,
        )
