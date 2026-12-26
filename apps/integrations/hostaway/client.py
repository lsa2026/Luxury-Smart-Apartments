"""The sole HTTP boundary for Hostaway API calls."""

import logging
import time
from collections.abc import Callable, Sequence
from datetime import date
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
from django.conf import settings
from django.core.cache import cache as default_cache

from .availability_validators import (
    CalendarDocument,
    PriceQuote,
    validate_calendar_response,
    validate_price_response,
)
from .exceptions import (
    HostawayAuthenticationError,
    HostawayAvailabilityError,
    HostawayConfigurationError,
    HostawayNetworkError,
    HostawayNotFoundError,
    HostawayRateLimitError,
    HostawayResponseError,
    HostawayServerError,
    HostawayTimeoutError,
)
from .identifiers import normalize_guest_charge, payment_identifier
from .listing_validators import (
    HostawayCollectionPage,
    HostawayObjectDocument,
    inspect_collection_response,
    inspect_object_response,
    validate_collection_response,
)
from .modification_validators import (
    HostawayReservationCancellationRequest,
    HostawayReservationUpdateRequest,
    ReservationObservationDocument,
    validate_reservation_observations,
)
from .reservation_validators import (
    HostawayReservationCreateRequest,
    HostawayReservationCreateResult,
    HostawayReservationSnapshot,
    validate_reservation_response,
)
from .token_provider import HostawayTokenProvider
from .validators import validate_reviews_page

logger = logging.getLogger(__name__)


class CacheBackend(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...

    def set(self, key: str, value: Any, timeout: int | None = None) -> None: ...


class HostawayClient:
    """Authenticated, retry-bounded Hostaway API client."""

    def __init__(
        self,
        *,
        access_token: str | None = None,
        base_url: str | None = None,
        client: httpx.Client | None = None,
        token_provider: HostawayTokenProvider | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        max_get_attempts: int | None = None,
        timeout: float | None = None,
        cache_backend: CacheBackend | None = None,
    ) -> None:
        self.base_url = (base_url if base_url is not None else settings.HOSTAWAY_BASE_URL).rstrip(
            "/"
        )
        self.sleeper = sleeper
        self.max_get_attempts = (
            max_get_attempts if max_get_attempts is not None else settings.HOSTAWAY_MAX_GET_ATTEMPTS
        )
        self._owns_client = client is None
        self._owns_token_provider = token_provider is None
        self.cache = cache_backend or default_cache

        if urlparse(self.base_url).scheme.lower() != "https":
            raise HostawayConfigurationError("Hostaway base URL must use HTTPS.")
        if self.max_get_attempts < 1:
            raise HostawayConfigurationError("Hostaway GET attempts must be at least one.")

        self._token_provider = token_provider or HostawayTokenProvider(
            access_token=access_token,
            base_url=self.base_url,
            sleeper=sleeper,
            timeout=timeout,
        )
        http_timeout = httpx.Timeout(
            connect=timeout or settings.HOSTAWAY_CONNECT_TIMEOUT,
            read=timeout or settings.HOSTAWAY_READ_TIMEOUT,
            write=timeout or settings.HOSTAWAY_READ_TIMEOUT,
            pool=timeout or settings.HOSTAWAY_CONNECT_TIMEOUT,
        )
        self._client = client or httpx.Client(
            base_url=self.base_url,
            timeout=http_timeout,
            headers={
                "Accept": "application/json",
                "Cache-Control": "no-cache",
                "User-Agent": "LuxurySmartApartments/0.3 (+hostaway-verification)",
            },
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
        if self._owns_token_provider:
            self._token_provider.close()

    def __enter__(self) -> "HostawayClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def authenticate(self) -> None:
        """Resolve credentials without returning them to the caller."""
        self._token_provider.get_token()

    @property
    def masked_account_id(self) -> str:
        return self._token_provider.masked_account_id

    def get_reviews(
        self,
        *,
        listing_map_ids: Sequence[int] | None = None,
        limit: int = 100,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str | None = None,
        reservation_id: str | None = None,
        review_type: str | None = None,
        statuses: Sequence[str] | None = None,
        departure_date_start: str | None = None,
        departure_date_end: str | None = None,
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Fetch and validate one page from GET /reviews."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100.")
        if offset < 0:
            raise ValueError("offset cannot be negative.")

        params: list[tuple[str, str | int]] = [
            ("limit", limit),
            ("offset", offset),
        ]
        optional_params: dict[str, str | None] = {
            "sortBy": sort_by,
            "sortOrder": sort_order,
            "reservationId": reservation_id,
            "type": review_type,
            "departureDateStart": departure_date_start,
            "departureDateEnd": departure_date_end,
        }
        params.extend((key, value) for key, value in optional_params.items() if value is not None)
        params.extend(
            (f"listingMapIds[{index}]", listing_id)
            for index, listing_id in enumerate(listing_map_ids or ())
        )
        params.extend((f"statuses[{index}]", status) for index, status in enumerate(statuses or ()))

        response = self._get_with_retry("/reviews", params=params)
        try:
            payload = response.json()
        except ValueError as exc:
            raise HostawayResponseError("Hostaway returned invalid JSON.") from exc
        return validate_reviews_page(payload)

    def get_listings(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        include_resources: bool = True,
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Fetch one documented page from GET /listings."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100.")
        if offset < 0:
            raise ValueError("offset cannot be negative.")
        document = self.get_listings_page(
            limit=limit,
            offset=offset,
            include_resources=include_resources,
        )
        page = validate_collection_response(
            {
                "status": document.status,
                "result": list(document.records),
                "count": document.count,
            }
        )
        return page

    def get_listings_page(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        include_resources: bool = True,
    ) -> HostawayCollectionPage:
        """Fetch a listing page while retaining the standard envelope metadata."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100.")
        if offset < 0:
            raise ValueError("offset cannot be negative.")
        payload = self._get_json(
            "/listings",
            params=[
                ("limit", limit),
                ("offset", offset),
                ("includeResources", int(include_resources)),
            ],
        )
        return inspect_collection_response(payload)

    def get_listing(
        self,
        listing_id: int,
        *,
        include_resources: bool = True,
    ) -> dict[str, Any]:
        """Fetch one listing and embedded resources from GET /listings/{id}."""
        return self.get_listing_document(
            listing_id,
            include_resources=include_resources,
        ).record

    def get_listing_document(
        self,
        listing_id: int,
        *,
        include_resources: bool = True,
    ) -> HostawayObjectDocument:
        """Fetch a listing while retaining its actual response envelope schema."""
        if listing_id <= 0:
            raise ValueError("listing_id must be positive.")
        payload = self._get_json(
            f"/listings/{listing_id}",
            params=[("includeResources", int(include_resources))],
        )
        return inspect_object_response(payload)

    def get_listing_currency_record(
        self,
        listing_id: int,
        *,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """Return only same-listing currency metadata, cached without the raw listing."""
        if isinstance(listing_id, bool) or not isinstance(listing_id, int) or listing_id <= 0:
            raise ValueError("listing_id must be positive.")
        cache_key = f"hostaway:listing-currency:v1:{listing_id}"
        if not bypass_cache:
            cached = self.cache.get(cache_key)
            if isinstance(cached, dict):
                return cached
        listing = self.get_listing(listing_id, include_resources=False)
        record = {
            "id": listing.get("id") if isinstance(listing, dict) else None,
            "currencyCode": listing.get("currencyCode") if isinstance(listing, dict) else None,
        }
        self.cache.set(
            cache_key,
            record,
            timeout=settings.HOSTAWAY_LISTING_CURRENCY_CACHE_TTL,
        )
        return record

    def get_amenities(self) -> list[dict[str, Any]]:
        """Fetch the documented global Hostaway amenity definitions."""
        return list(self.get_amenities_page().records)

    def get_amenities_page(self) -> HostawayCollectionPage:
        """Fetch amenity definitions with their standard response metadata."""
        payload = self._get_json("/amenities", params=[])
        return inspect_collection_response(payload)

    def get_listing_calendar(
        self,
        listing_id: int,
        *,
        start_date: date,
        end_date: date,
        include_resources: bool = False,
    ) -> CalendarDocument:
        """Fetch and validate a bounded calendar window without reservation resources."""
        self._validate_stay_range(
            listing_id=listing_id,
            start_date=start_date,
            end_date=end_date,
        )
        payload = self._get_json(
            f"/listings/{listing_id}/calendar",
            params=[
                ("startDate", start_date.isoformat()),
                ("endDate", end_date.isoformat()),
                ("includeResources", int(include_resources)),
            ],
        )
        return validate_calendar_response(payload)

    def calculate_price(
        self,
        listing_id: int,
        *,
        check_in: date,
        check_out: date,
        guests: int,
        bypass_currency_cache: bool = False,
        currency_override: str = "",
    ) -> PriceQuote:
        """Calculate a price with priceDetails v2; this never creates a reservation."""
        self._validate_stay_range(
            listing_id=listing_id,
            start_date=check_in,
            end_date=check_out,
        )
        if isinstance(guests, bool) or not isinstance(guests, int) or guests <= 0:
            raise ValueError("guests must be a positive integer.")
        payload = self._post_json(
            f"/listings/{listing_id}/calendar/priceDetails",
            json_body={
                "startingDate": check_in.isoformat(),
                "endingDate": check_out.isoformat(),
                "numberOfGuests": guests,
                "version": 2,
            },
        )
        listing_currency_record = self.get_listing_currency_record(
            listing_id,
            bypass_cache=bypass_currency_cache,
        )
        return validate_price_response(
            payload,
            listing_id=listing_id,
            check_in=check_in,
            check_out=check_out,
            guests=guests,
            listing_response=listing_currency_record,
            currency_override=currency_override,
        )

    def create_reservation_with_price_details(
        self,
        request: HostawayReservationCreateRequest,
    ) -> HostawayReservationCreateResult:
        """Create a reservation only when the explicit live-booking flag is enabled."""
        if not settings.HOSTAWAY_LIVE_BOOKING_ENABLED:
            raise HostawayConfigurationError("hostaway_live_booking_disabled")
        payload = request.to_payload()
        provider = request.provider.strip()
        if not provider or len(provider) > 65:
            raise HostawayConfigurationError("hostaway_reservation_provider_invalid")
        response_payload = self._post_json(
            "/reservations",
            json_body=payload,
            params=[("provider", provider)],
        )
        return HostawayReservationCreateResult(
            snapshot=validate_reservation_response(response_payload)
        )

    def get_reservation(self, reservation_id: int) -> HostawayReservationSnapshot:
        """Retrieve and sanitize one authoritative Hostaway reservation."""
        if isinstance(reservation_id, bool) or not isinstance(reservation_id, int):
            raise ValueError("reservation_id must be a positive integer.")
        if reservation_id <= 0:
            raise ValueError("reservation_id must be a positive integer.")
        payload = self._get_json(f"/reservations/{reservation_id}", params=[])
        return validate_reservation_response(payload)

    def get_reservation_invoice_data(self, reservation_id: int) -> dict:
        """Owner-only billing lookup; callers must allowlist before storing any fields."""
        _validate_reservation_id(reservation_id)
        payload = self._get_json(f"/reservations/{reservation_id}", params=[])
        validate_reservation_response(payload)
        return payload

    def get_paid_source_document(self, reservation_id: int) -> dict:
        """Read only: paid-source validates identity/scope before isolating bad money data.

        Other invoice/booking consumers keep their existing strict DTO boundary.
        """
        _validate_reservation_id(reservation_id)
        return self._get_json(f"/reservations/{reservation_id}", params=[])

    def invoice_search_page(self, *, after_id=None):
        """Bounded owner lookup; phone matching stays in memory, not in URL logs."""
        return self._reservation_search_page(after_id=after_id)

    def guest_contact_search_page(self, *, after_id=None):
        return self._reservation_search_page(after_id=after_id, limit=100)

    def _reservation_search_page(self, *, after_id, limit=50):
        params = [("limit", limit), ("includeResources", 0)]
        if after_id is not None:
            _validate_reservation_id(after_id)
            params.append(("afterId", after_id))
        payload = self._get_json("/reservations", params=params)
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise HostawayResponseError("Invalid invoice search response.")
        rows, _ = validate_collection_response(payload)
        if len(rows) > limit:
            raise HostawayResponseError("Unbounded reservation search response.")
        ids = [row.get("id") for row in rows]
        if any(type(value) is not int or value <= 0 for value in ids) or len(set(ids)) != len(ids):
            raise HostawayResponseError("Invalid invoice search identities.")
        if after_id in ids:
            raise HostawayResponseError("Reservation search cursor did not advance.")
        return rows

    def account_booking_history_page(self, *, email: str, after_id=None):
        """Documented email filter; callers MUST recheck email AND verified phone.

        No date/channel filter: past, future and cancelled records are included.
        No request/response body, email or URL is logged by this boundary.
        """
        if not isinstance(email, str) or not email or len(email) > 254:
            raise ValueError("Invalid history identity.")
        params = [("limit", 100), ("includeResources", 0), ("guestEmail", email)]
        if after_id is not None:
            _validate_reservation_id(after_id)
            params.append(("afterId", after_id))
        payload = self._get_json("/reservations", params=params)
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise HostawayResponseError("Invalid account history response.")
        rows, _ = validate_collection_response(payload)
        if len(rows) > 100:
            raise HostawayResponseError("Unbounded account history response.")
        identifiers = [row.get("id") for row in rows]
        if any(type(value) is not int or value <= 0 for value in identifiers):
            raise HostawayResponseError("Invalid account history identities.")
        if len(set(identifiers)) != len(identifiers):
            raise HostawayResponseError("Repeated account history identities.")
        return rows

    def guest_stay_page(self, departure_start: date, arrival_end: date, *, after_id=None):
        """Read one bounded date-window page for exact phone matching in memory."""
        params = [
            ("limit", 100),
            ("includeResources", 0),
            ("departureStartDate", departure_start.isoformat()),
            ("arrivalEndDate", arrival_end.isoformat()),
        ]
        if after_id is not None:
            if type(after_id) is not int or after_id <= 0:
                raise ValueError("Invalid stay page cursor.")
            params.append(("afterId", after_id))
        value = self._get_json("/reservations", params=params)
        if not isinstance(value, dict) or value.get("status") != "success":
            raise HostawayResponseError("Invalid stay page response.")
        rows, _ = validate_collection_response(value)
        if len(rows) > 100:
            raise HostawayResponseError("Unbounded stay page response.")
        return rows

    def guest_history_page(self, departure_end: date, *, after_id=None):
        """Read past stays across channels without a phone/name query parameter."""
        params = [
            ("limit", 100),
            ("includeResources", 0),
            ("departureEndDate", departure_end.isoformat()),
        ]
        if after_id is not None:
            if type(after_id) is not int or after_id <= 0:
                raise ValueError("Invalid history cursor.")
            params.append(("afterId", after_id))
        value = self._get_json("/reservations", params=params)
        if not isinstance(value, dict) or value.get("status") != "success":
            raise HostawayResponseError("Invalid history response.")
        rows, _ = validate_collection_response(value)
        if len(rows) > 100:
            raise HostawayResponseError("Unbounded history page.")
        return rows

    def retrieve_reservation_observations(
        self,
        *,
        listing_id: int,
        limit: int = 20,
    ) -> ReservationObservationDocument:
        """Read a PII-free projection of reservations for verification only."""
        if isinstance(listing_id, bool) or not isinstance(listing_id, int) or listing_id <= 0:
            raise ValueError("listing_id must be a positive integer.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100.")
        payload = self._get_json(
            "/reservations",
            params=[
                ("listingId", listing_id),
                ("limit", limit),
                ("includeResources", 0),
            ],
        )
        return validate_reservation_observations(payload, limit=limit)

    def get_guest_charges(self, reservation_id: int) -> list[dict]:
        _validate_reservation_id(reservation_id)
        # Refuse truncated results rather than risking a duplicate receipt.
        payload = self._get_json(
            "/guestPayments/charges",
            params=[("reservationId", reservation_id), ("limit", 100), ("offset", 0)],
        )
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise HostawayResponseError("Invalid guest charges response.")
        records = payload.get("result")
        if not isinstance(records, list) or len(records) >= 100:
            raise HostawayResponseError("Incomplete guest charges response.")
        return [normalize_guest_charge(row, reservation_id=reservation_id) for row in records]

    def create_offline_paid_charge(
        self,
        reservation_id: int,
        *,
        title: str,
        amount: object,
        currency: str,
        description: str,
        paid_at: object,
    ) -> dict:
        """Documented offline receipt endpoint: it does NOT charge a card."""
        if not settings.HOSTAWAY_FINANCIAL_RECEIPTS_ENABLED:
            raise HostawayConfigurationError("hostaway_financial_receipts_disabled")
        _validate_reservation_id(reservation_id)
        payload = self._post_json(
            f"/guestPayments/charges/{reservation_id}",
            json_body={
                "title": title,
                "description": description,
                "amount": str(amount),
                "paymentMethod": "credit_card",
                "status": "paid",
                "scheduledDate": paid_at.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        result = payload.get("result") if isinstance(payload, dict) else None
        from decimal import Decimal

        if isinstance(result, dict):
            result = normalize_guest_charge(result, reservation_id=reservation_id)
        if not isinstance(result, dict) or (
            payload.get("status") != "success"
            or result.get("reservationId") != payment_identifier(reservation_id)
            or result.get("status") != "paid"
            or result.get("currency") != currency
            or result.get("title") != title
            or Decimal(str(result.get("amount"))) != amount
            or result.get("paymentProvider") != "offline"
        ):
            raise HostawayResponseError("Offline receipt response mismatch.")
        return result

    def update_reservation(
        self,
        reservation_id: int,
        request: HostawayReservationUpdateRequest,
        *,
        extension: bool = False,
    ) -> HostawayReservationSnapshot:
        """Future PUT boundary; disabled unless every relevant live flag is explicit."""
        if not settings.HOSTAWAY_LIVE_MODIFICATION_ENABLED:
            raise HostawayConfigurationError("hostaway_live_modification_disabled")
        if extension and not settings.HOSTAWAY_LIVE_EXTENSION_ENABLED:
            raise HostawayConfigurationError("hostaway_live_extension_disabled")
        _validate_reservation_id(reservation_id)
        self._put_json(
            f"/reservations/{reservation_id}",
            json_body=request.to_payload(),
        )
        return self.get_reservation(reservation_id)

    def cancel_reservation(
        self,
        reservation_id: int,
        request: HostawayReservationCancellationRequest,
    ) -> HostawayReservationSnapshot:
        """Future cancellation PUT boundary; never enabled implicitly."""
        if not settings.HOSTAWAY_LIVE_CANCELLATION_ENABLED:
            raise HostawayConfigurationError("hostaway_live_cancellation_disabled")
        if not settings.BOOKING_AUTOMATIC_CANCELLATION_ENABLED:
            raise HostawayConfigurationError("automatic_cancellation_disabled")
        _validate_reservation_id(reservation_id)
        self._put_json(
            f"/reservations/{reservation_id}/statuses/cancelled",
            json_body=request.to_payload(),
        )
        return self.get_reservation(reservation_id)

    def update_day_use_phone(
        self, reservation_id, *, phone, listing_map_id, arrival, departure, amount, source
    ):
        """Exact day-use identity, a phone-only PUT and authoritative readback."""
        from apps.core.phone_numbers import normalize_phone_number

        if not settings.HOSTAWAY_LIVE_BOOKING_ENABLED or source != "LSA_DayUse":
            raise HostawayConfigurationError("day_use_phone_update_disabled")
        _validate_reservation_id(reservation_id)
        current = self.get_reservation(reservation_id)
        if (
            current.source != source
            or current.channel_id != 2000
            or current.listing_map_id != listing_map_id
            or current.check_in != arrival
            or current.check_out != departure
            or current.total_price != amount
            or current.currency != "SAR"
            or current.status.casefold() not in {"new", "confirmed", "modified"}
        ):
            raise HostawayConfigurationError("day_use_phone_identity_mismatch")
        expected = normalize_phone_number(phone)
        self._put_json(f"/reservations/{reservation_id}", json_body={"phone": expected})
        document = self._get_json(f"/reservations/{reservation_id}", params=[])
        after = validate_reservation_response(document)
        if (
            after.reservation_id != current.reservation_id
            or after.source != source
            or after.listing_map_id != listing_map_id
            or after.check_in != arrival
            or after.check_out != departure
            or after.total_price != amount
            or after.currency != "SAR"
            or after.status.casefold() not in {"new", "confirmed", "modified"}
            or normalize_phone_number(document["result"].get("phone", "")) != expected
        ):
            raise HostawayConfigurationError("day_use_phone_readback_mismatch")
        return after

    RESERVATION_CONTACT_FIELDS = frozenset(
        (
            "phone",
            "guestName",
            "guestFirstName",
            "guestLastName",
            "guestEmail",
            "guestAddress",
            "guestCity",
            "guestState",
            "guestZipCode",
            "guestCountry",
        )
    )

    def write_reservation_contact(self, reservation_id: int, *, changes: dict[str, str]):
        """Write only allowlisted guest contact fields through a single Hostaway PUT."""
        self._write_reservation_editor(reservation_id, changes, self.RESERVATION_CONTACT_FIELDS)

    def write_reservation_classification(self, reservation_id: int, *, changes: dict[str, str]):
        """Apply the editor's verified Host note and any explicitly changed contact values."""
        if not settings.HOSTAWAY_QUICK_CLASSIFICATION_WRITE_ENABLED:
            raise HostawayConfigurationError("hostaway_classification_write_disabled")
        if "hostNote" not in changes:
            raise HostawayConfigurationError("hostaway_reservation_note_required")
        self._write_reservation_editor(
            reservation_id, changes, self.RESERVATION_CONTACT_FIELDS | {"hostNote"}
        )

    def _write_reservation_editor(self, reservation_id, changes, allowed_fields):
        from apps.core.phone_numbers import normalize_phone_number

        _validate_reservation_id(reservation_id)
        if not settings.HOSTAWAY_LIVE_BOOKING_ENABLED:
            raise HostawayConfigurationError("hostaway_live_booking_disabled")
        if (
            not changes
            or set(changes) - allowed_fields
            or any(not isinstance(value, str) for value in changes.values())
        ):
            raise HostawayConfigurationError("hostaway_reservation_contact_invalid")
        if "phone" in changes:
            changes = {**changes, "phone": normalize_phone_number(changes["phone"])}
        # Do not retry this write, including an authentication response.
        response = self._request_put(
            f"/reservations/{reservation_id}",
            json_body=changes,
            token=self._token_provider.get_token(),
        )
        self._raise_for_response(response, retry_exhausted=False)

    def cancel_morning_reservation(self, reservation_id: int) -> HostawayReservationSnapshot:
        """Reverse only an explicitly recorded MorningStay; no automatic cancellation."""
        if not settings.HOSTAWAY_LIVE_BOOKING_ENABLED:
            raise HostawayConfigurationError("hostaway_live_booking_disabled")
        _validate_reservation_id(reservation_id)
        current = self.get_reservation(reservation_id)
        if current.source != "LSA_MorningStay" or current.channel_id != 2000:
            raise HostawayConfigurationError("not_a_morning_reservation")
        self._put_json(
            f"/reservations/{reservation_id}/statuses/cancelled",
            json_body={"cancelledBy": "host"},
        )
        return self.get_reservation(reservation_id)

    def cancel_day_use_reservation(self, reservation_id: int) -> HostawayReservationSnapshot:
        """Reverse only an explicitly recorded DayUse; no automatic cancellation."""
        if not settings.HOSTAWAY_LIVE_BOOKING_ENABLED:
            raise HostawayConfigurationError("hostaway_live_booking_disabled")
        _validate_reservation_id(reservation_id)
        current = self.get_reservation(reservation_id)
        if current.source != "LSA_DayUse" or current.channel_id != 2000:
            raise HostawayConfigurationError("not_a_day_use_reservation")
        self._put_json(
            f"/reservations/{reservation_id}/statuses/cancelled",
            json_body={"cancelledBy": "host"},
        )
        return self.get_reservation(reservation_id)

    def _get_json(
        self,
        path: str,
        *,
        params: list[tuple[str, str | int]],
    ) -> Any:
        response = self._get_with_retry(path, params=params)
        try:
            return response.json()
        except ValueError as exc:
            raise HostawayResponseError("Hostaway returned invalid JSON.") from exc

    def _post_json(
        self,
        path: str,
        *,
        json_body: dict[str, Any],
        params: list[tuple[str, str | int]] | None = None,
    ) -> Any:
        response = self._authenticated_post(path, json_body=json_body, params=params or [])
        self._raise_for_response(response, retry_exhausted=False)
        try:
            return response.json()
        except ValueError as exc:
            raise HostawayResponseError("Hostaway returned invalid JSON.") from exc

    def _put_json(self, path: str, *, json_body: dict[str, Any]) -> Any:
        response = self._authenticated_put(path, json_body=json_body)
        self._raise_for_response(response, retry_exhausted=False)
        try:
            return response.json()
        except ValueError as exc:
            raise HostawayResponseError("Hostaway returned invalid JSON.") from exc

    def _get_with_retry(
        self,
        path: str,
        *,
        params: list[tuple[str, str | int]],
    ) -> httpx.Response:
        for attempt in range(1, self.max_get_attempts + 1):
            response = self._authenticated_get(path, params=params)

            if response.status_code == 429 or response.status_code >= 500:
                if attempt < self.max_get_attempts:
                    delay = self._retry_delay(response, attempt)
                    logger.warning(
                        "Hostaway GET retry scheduled: status=%s attempt=%s",
                        response.status_code,
                        attempt,
                    )
                    self.sleeper(delay)
                    continue
                if response.status_code == 429:
                    raise HostawayRateLimitError(
                        "Hostaway rate limit persisted after bounded retries."
                    )
                raise HostawayServerError("Hostaway server error persisted after bounded retries.")
            self._raise_for_response(response, retry_exhausted=True)
            return response

        raise HostawayNetworkError("Hostaway GET request did not complete.")

    def _authenticated_get(
        self,
        path: str,
        *,
        params: list[tuple[str, str | int]],
    ) -> httpx.Response:
        token = self._token_provider.get_token()
        response = self._request_get(path, params=params, token=token)
        if response.status_code != 403:
            return response

        self._token_provider.invalidate()
        try:
            refreshed_token = self._token_provider.get_token(force_refresh=True)
        except HostawayConfigurationError as exc:
            raise HostawayAuthenticationError(
                "Hostaway returned HTTP 403 and token refresh is not configured."
            ) from exc
        return self._request_get(path, params=params, token=refreshed_token)

    def _authenticated_post(
        self,
        path: str,
        *,
        json_body: dict[str, Any],
        params: list[tuple[str, str | int]] | None = None,
    ) -> httpx.Response:
        token = self._token_provider.get_token()
        response = self._request_post(
            path,
            json_body=json_body,
            params=params or [],
            token=token,
        )
        if response.status_code != 403:
            return response

        self._token_provider.invalidate()
        try:
            refreshed_token = self._token_provider.get_token(force_refresh=True)
        except HostawayConfigurationError as exc:
            raise HostawayAuthenticationError(
                "Hostaway returned HTTP 403 and token refresh is not configured."
            ) from exc
        return self._request_post(
            path,
            json_body=json_body,
            params=params or [],
            token=refreshed_token,
        )

    def _authenticated_put(
        self,
        path: str,
        *,
        json_body: dict[str, Any],
    ) -> httpx.Response:
        token = self._token_provider.get_token()
        response = self._request_put(path, json_body=json_body, token=token)
        if response.status_code != 403:
            return response
        self._token_provider.invalidate()
        try:
            refreshed_token = self._token_provider.get_token(force_refresh=True)
        except HostawayConfigurationError as exc:
            raise HostawayAuthenticationError(
                "Hostaway returned HTTP 403 and token refresh is not configured."
            ) from exc
        return self._request_put(path, json_body=json_body, token=refreshed_token)

    def _request_get(
        self,
        path: str,
        *,
        params: list[tuple[str, str | int]],
        token: str,
    ) -> httpx.Response:
        try:
            return self._client.get(
                path,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.TimeoutException as exc:
            raise HostawayTimeoutError("Hostaway request timed out.") from exc
        except httpx.NetworkError as exc:
            raise HostawayNetworkError("Hostaway network request failed.") from exc

    def _request_post(
        self,
        path: str,
        *,
        json_body: dict[str, Any],
        params: list[tuple[str, str | int]],
        token: str,
    ) -> httpx.Response:
        try:
            return self._client.post(
                path,
                json=json_body,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
        except httpx.TimeoutException as exc:
            raise HostawayTimeoutError("Hostaway request timed out.") from exc
        except httpx.NetworkError as exc:
            raise HostawayNetworkError("Hostaway network request failed.") from exc

    def _request_put(
        self,
        path: str,
        *,
        json_body: dict[str, Any],
        token: str,
    ) -> httpx.Response:
        try:
            return self._client.put(
                path,
                json=json_body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
        except httpx.TimeoutException as exc:
            raise HostawayTimeoutError("Hostaway write result is uncertain after timeout.") from exc
        except httpx.NetworkError as exc:
            raise HostawayNetworkError(
                "Hostaway write result is uncertain after a network error."
            ) from exc

    @staticmethod
    def _raise_for_response(
        response: httpx.Response,
        *,
        retry_exhausted: bool,
    ) -> None:
        if response.status_code in (401, 403):
            raise HostawayAuthenticationError(
                f"Hostaway rejected credentials with HTTP {response.status_code}."
            )
        if response.status_code == 404:
            raise HostawayNotFoundError("The requested Hostaway resource was not found.")
        if response.status_code == 429:
            suffix = " after bounded retries" if retry_exhausted else ""
            raise HostawayRateLimitError(f"Hostaway rate limit persisted{suffix}.")
        if response.status_code >= 500:
            suffix = " after bounded retries" if retry_exhausted else ""
            raise HostawayServerError(f"Hostaway server error persisted{suffix}.")
        if response.status_code in (400, 409, 422):
            raise HostawayAvailabilityError(
                "Hostaway could not calculate this stay under the current restrictions."
            )
        if response.is_error:
            raise HostawayResponseError(
                f"Hostaway returned unexpected HTTP {response.status_code}."
            )

    @staticmethod
    def _validate_stay_range(
        *,
        listing_id: int,
        start_date: date,
        end_date: date,
    ) -> None:
        if isinstance(listing_id, bool) or not isinstance(listing_id, int) or listing_id <= 0:
            raise ValueError("listing_id must be positive.")
        if not isinstance(start_date, date) or not isinstance(end_date, date):
            raise ValueError("start_date and end_date must be date values.")
        days = (end_date - start_date).days
        if days < 1:
            raise ValueError("end_date must be after start_date.")
        if days > 366:
            raise ValueError("Hostaway calendar windows cannot exceed 366 days.")

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(30.0, max(0.0, float(retry_after)))
            except ValueError:
                pass
        return min(4.0, 0.5 * (2 ** (attempt - 1)))


def _validate_reservation_id(reservation_id: int) -> None:
    if (
        isinstance(reservation_id, bool)
        or not isinstance(reservation_id, int)
        or reservation_id <= 0
    ):
        raise ValueError("reservation_id must be a positive integer.")
