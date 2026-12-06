"""Private staging reader. No Ads dispatch, receipt creation or financial writes.

Hostaway currently exposes paymentStatus but the observed charge document does
not prove actual paid time, refunds or test provenance. Keep those cases held;
never substitute scheduledDate or updatedOn for a payment event.
"""

from datetime import UTC, datetime

from django.utils.crypto import salted_hmac

from .purchase_correlation import read_hostaway_purchase

RIYADH_LISTINGS = frozenset({315814, 315815, 315816, 325961, 343666})


class SourceIncomplete(ValueError):
    pass


def _identity(value):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdecimal():
        raise SourceIncomplete("invalid_source_identity")
    identity = int(value)
    if not 0 < identity <= 9223372036854775807:
        raise SourceIncomplete("invalid_source_identity")
    return identity


def _pages(client, endpoint, params, identity_field, expected_scope, scope_field):
    seen = set()
    rows = []
    for page in range(200):
        value = client._get_json(endpoint, params=[*params, ("limit", 100), ("offset", page * 100)])
        batch = value.get("result") if isinstance(value, dict) else None
        if (
            not isinstance(value, dict)
            or value.get("status") != "success"
            or not isinstance(batch, list)
            or len(batch) > 100
        ):
            raise SourceIncomplete("invalid_collection")
        for row in batch:
            if not isinstance(row, dict) or _identity(row.get(scope_field)) != expected_scope:
                raise SourceIncomplete("scope_mismatch")
            identity = _identity(row.get(identity_field))
            if identity in seen:
                raise SourceIncomplete("pagination_identity_overlap")
            seen.add(identity)
        rows.extend(batch)
        if len(batch) < 100:
            count = value.get("count")
            if count is not None and (isinstance(count, bool) or str(count) != str(len(rows))):
                # Some providers report page count; do not accept an ambiguous total.
                raise SourceIncomplete("collection_count_mismatch")
            return rows, page + 1
    raise SourceIncomplete("pagination_limit")


def read_paid_staging(client, listing_id):
    """Return a complete private property batch or fail without a checkpoint.

    Caller owns any later private staging write. Empty export_rows is deliberate:
    no live export until paid-time/refund/test/matching evidence is frozen.
    """
    listing_id = _identity(listing_id)
    if listing_id not in RIYADH_LISTINGS:
        raise SourceIncomplete("listing_out_of_scope")
    reservations, pages = _pages(
        client,
        "/reservations",
        [("listingId", listing_id), ("includeResources", 0)],
        "id",
        listing_id,
        "listingMapId",
    )
    staged = []
    charge_pages = 0
    for row in reservations:
        if str(row.get("paymentStatus", "")).lower() != "paid":
            continue
        identity = _identity(row["id"])
        charges, count = _pages(
            client,
            "/guestPayments/charges",
            [("reservationId", identity)],
            "id",
            identity,
            "reservationId",
        )
        charge_pages += count
        correlation = read_hostaway_purchase(identity)
        reasons = ["paid_event_refund_and_matching_evidence_not_verified"]
        if str(row.get("status", "")).lower() not in {"new", "modified", "confirmed"}:
            reasons.append("reservation_not_active")
        if row.get("isTest") is not False and not (
            correlation["correlation_state"] != "not_in_site" and not correlation["is_test"]
        ):
            reasons.append("test_provenance_unknown_or_test")
        if correlation.get("is_extension"):
            reasons.append("extension_not_new_booking")
        if any(
            p.get("payment_revision") or p.get("partial_amount")
            for p in correlation.get("payment_evidence", [])
        ):
            reasons.append("payment_revision_or_partial")
        if correlation["correlation_state"] == "multiple_transactions":
            reasons.append("multiple_transactions_require_review")
        if any("refund" in str(c.get("status", "")).lower() for c in charges):
            reasons.append("refund_observed")
        staged.append(
            {
                "source_record_id": salted_hmac(
                    "ads-hostaway-private-source.v1", str(identity), algorithm="sha256"
                ).hexdigest(),
                "hostaway_reservation_id": str(identity),
                "listing_map_id": listing_id,
                "source_updated_at": row.get("updatedOn"),
                "order_id": correlation.get("website_transaction_id_exact"),
                "conversion_time": None,
                "conversion_value": None,
                "currency_code": None,
                "email_sha256": None,
                "phone_sha256": None,
                "ad_user_data": None,
                "record_state": "withheld",
                "charge_count": len(charges),
                "correlation": correlation,
                "state": "held",
                "reasons": reasons,
            }
        )
    return {
        "contract_version": "site01-hostaway-paid-staging-1",
        "read_at": datetime.now(UTC).isoformat(),
        "listing_map_id": listing_id,
        "reservation_pages": pages,
        "reservation_rows": len(reservations),
        "charge_pages": charge_pages,
        "complete": True,
        "private_candidates": staged,
        "export_rows": [],
        "dispatch_allowed": False,
    }
