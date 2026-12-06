"""Bounded, complete filtered charges GET; no writes or paid-only filtering."""

from apps.integrations.hostaway.identifiers import normalize_guest_charge

from .site_paid_purchase import RIYADH_LISTINGS

MAX_CHARGES = 2000


def read_riyadh_charges(client):
    result, seen, expected, offset = [], set(), None, 0
    while True:
        payload = client._get_json(
            "/guestPayments/charges",
            params=[
                *(("listingMapIds[]", x) for x in sorted(RIYADH_LISTINGS)),
                ("limit", 100),
                ("offset", offset),
            ],
        )
        if (
            not isinstance(payload, dict)
            or payload.get("status") != "success"
            or type(payload.get("count")) is not int
        ):
            raise ValueError("charge_collection_incomplete")
        count = payload["count"]
        if expected is None:
            expected = count
        page = payload.get("result")
        if (
            count != expected
            or not 0 <= count <= MAX_CHARGES
            or not isinstance(page, list)
            or len(page) > 100
        ):
            raise ValueError("charge_collection_incomplete")
        if not page:
            if len(result) != expected:
                raise ValueError("charge_collection_incomplete")
            return result
        for raw in page:
            if not isinstance(raw, dict) or str(raw.get("listingMapId")) not in {
                str(x) for x in RIYADH_LISTINGS
            }:
                raise ValueError("charge_listing_scope_mismatch")
            row = normalize_guest_charge(raw, reservation_id=raw.get("reservationId"))
            if row["id"] in seen:
                raise ValueError("charge_collection_incomplete")
            seen.add(row["id"])
            result.append(row)
        offset += len(page)
        if len(result) > expected or len(result) > MAX_CHARGES:
            raise ValueError("charge_collection_incomplete")
