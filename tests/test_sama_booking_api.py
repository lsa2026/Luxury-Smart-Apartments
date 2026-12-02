import hashlib
import uuid
from dataclasses import replace

import pytest
from django.contrib.auth import get_user_model
from django.test import Client, override_settings

from apps.notifications.models import AuditLog
from apps.payments.models import PaymentRequestDelivery, ReservationPaymentRequest
from apps.reservations import sama_booking_api as api
from apps.reservations.manual_bookings import (
    create_manual_booking_draft,
    create_manual_booking_in_hostaway,
)
from apps.reservations.models import ManualBookingDraft, Reservation
from apps.reservations.operations_forms import ManualBookingAvailabilityForm
from tests.test_booking_models_services import make_availability, make_property
from tests.test_hyperpay import HYPERPAY_SETTINGS
from tests.test_manual_booking_operations_phase61 import (
    FakeAvailabilityService,
    FakeManualHostawayBookingService,
)

pytestmark = pytest.mark.django_db
TOKEN = "ab" * 32
HEADERS = {"HTTP_AUTHORIZATION": "Bearer " + TOKEN}
ENABLED = override_settings(
    SAMA_BOOKING_ENABLED=True, SAMA_BOOKING_KEY_SHA256=hashlib.sha256(TOKEN.encode()).hexdigest()
)


@pytest.fixture(autouse=True)
def payment_settings(settings, monkeypatch):
    from datetime import timedelta

    from django.utils import timezone

    for name, value in HYPERPAY_SETTINGS.items():
        setattr(settings, name, value)
    settings.RESERVATION_PAYMENT_LINKS_ENABLED = True
    settings.HOSTAWAY_DIRECT_CHANNEL_ID = 2000
    settings.MESSAGE_PAYMENT_REQUEST_SOURCE_V2_ENABLED = True
    settings.MESSAGE_PAYMENT_REQUEST_SOURCE_CUTOVER_AT = (
        timezone.now() - timedelta(days=1)
    ).isoformat()
    settings.MESSAGE_SOURCE_V2_ENABLED = True
    settings.MESSAGE_SOURCE_AUTH_ENABLED = True
    settings.MESSAGE_SOURCE_RELAY_ENABLED = True
    settings.WEBSITE_GUEST_MESSAGE_TRANSPORT = "ycloud_central"
    settings.MESSAGE_SOURCE_CUTOVER_AT = (timezone.now() - timedelta(days=1)).isoformat()

    def never(*args, **kwargs):
        raise AssertionError("No live network in synthetic booking tests")

    monkeypatch.setattr("httpx.Client.request", never)


def post(path, data):
    return Client(enforce_csrf_checks=True).post(
        path, data=data, content_type="application/json", secure=True, **HEADERS
    )


def prepared(monkeypatch, guests=3, language="en"):
    property_obj = make_property()
    property_obj.hostaway_listing_map_id = 8001
    property_obj.save(update_fields=["hostaway_listing_map_id"])
    available = make_availability(property_obj)
    available = replace(available, quote=replace(available.quote, guests=guests))
    captured = []

    def fake_create(**kwargs):
        captured.append(kwargs)
        return create_manual_booking_draft(
            **kwargs, availability_service=FakeAvailabilityService(available)
        )

    monkeypatch.setattr(api, "create_manual_booking_draft", fake_create)
    data = {
        "request_id": str(uuid.uuid4()),
        "property_slug": property_obj.slug,
        "check_in": available.quote.check_in.isoformat(),
        "check_out": available.quote.check_out.isoformat(),
        "guests": guests,
        "language": language,
    }
    result = post("/reservations/sama/prepare/", data)
    assert result.status_code == 200, result.json()
    return data, result.json()["booking"], captured


def guest(quote):
    return {
        "guest_first_name": "Synthetic",
        "guest_last_name": "Guest",
        "guest_email": "guest@example.invalid",
        "guest_phone": "+16502530000",
        "accepted_total": quote["total"],
        "currency": quote["currency"],
        "terms_accepted": True,
        "contract_version": api.guest_payment.VERSION,
        "billing_address": {
            "billing_street1": "Synthetic Street 10",
            "billing_city": "Riyadh",
            "billing_state": "Riyadh",
            "billing_country": "SA",
            "billing_postcode": "12345",
        },
        "guest_language": quote["language"],
    }


@ENABLED
def test_api_requires_bearer_and_https_even_with_session_login():
    client = Client()
    path = "/reservations/sama/health/"
    assert client.get(path, secure=True).status_code == 401
    assert client.get(path, **HEADERS).status_code == 403
    assert (
        client.get(path, secure=True, HTTP_AUTHORIZATION="Bearer " + "cd" * 32).status_code == 401
    )
    assert client.get(path, secure=True, **HEADERS).json()["code"] == "ready"
    assert client.post(path, secure=True, **HEADERS).status_code == 405
    assert get_user_model().objects.count() == 0


def test_api_disabled_by_default():
    assert Client().get("/reservations/sama/health/", secure=True, **HEADERS).status_code == 503


@ENABLED
def test_prepare_preserves_guests_and_idempotency_without_booking_or_messaging(monkeypatch):
    data, quote, captured = prepared(monkeypatch)
    assert quote["guests"] == captured[0]["guests"] == 3
    assert Reservation.objects.count() == 0
    assert post("/reservations/sama/prepare/", data).json()["booking"] == quote
    assert len(captured) == 1 and ManualBookingDraft.objects.count() == 1
    changed = {**data, "guests": 2}
    assert post("/reservations/sama/prepare/", changed).status_code == 409
    user = get_user_model().objects.get(username=api.ACTOR)
    assert not user.is_staff and not user.is_superuser and not user.has_usable_password()
    audit = AuditLog.objects.get(action="sama.booking_prepared")
    assert audit.actor_user == user and "guest@example.invalid" not in audit.summary


@ENABLED
@pytest.mark.parametrize("guests", [True, 0, -1, 21, "2"])
def test_invalid_guest_count_does_not_call_provider(monkeypatch, guests):
    def never(**kwargs):
        raise AssertionError("Provider must not be called")

    monkeypatch.setattr(api, "create_manual_booking_draft", never)
    data = {
        "request_id": str(uuid.uuid4()),
        "property_slug": "unknown",
        "check_in": "2026-11-10",
        "check_out": "2026-11-12",
        "guests": guests,
    }
    assert post("/reservations/sama/prepare/", data).status_code == 400


@ENABLED
@pytest.mark.parametrize("language,country", [("ar", "SA"), ("en", "US"), ("fr", "FR")])
def test_confirm_creates_once_and_queues_same_guest_link_once(
    monkeypatch, django_capture_on_commit_callbacks, language, country
):
    from apps.reservations.services.reservation_payloads import build_hostaway_reservation_request

    data, quote, _ = prepared(monkeypatch, language=language)
    creates, sends = [], []
    payloads = []

    class BookingProvider(FakeManualHostawayBookingService):
        def create_manual_reservation_before_payment(self, reservation):
            current_quote = make_availability(reservation.property).quote
            current_quote = replace(current_quote, guests=reservation.guests)
            payloads.append(
                build_hostaway_reservation_request(reservation, current_quote=current_quote)
            )
            return super().create_manual_reservation_before_payment(reservation)

    def create(*, draft_id):
        creates.append(draft_id)
        result = create_manual_booking_in_hostaway(
            draft_id=draft_id, booking_service=BookingProvider()
        )
        result.reservation.is_test = True
        result.reservation.save(update_fields=["is_test"])
        return result

    monkeypatch.setattr(api, "create_manual_booking_in_hostaway", create)
    monkeypatch.setattr("apps.payments.payment_link_tasks._dispatch", sends.append)
    path = f"/reservations/sama/{data['request_id']}/confirm/"
    details = guest(quote)
    details["billing_address"]["billing_country"] = country
    details.pop("guest_language")  # The persisted conversation language is sufficient.
    with django_capture_on_commit_callbacks(execute=True):
        first = post(path, details)
    assert first.status_code == 200, first.json()
    assert first.json()["booking"]["hostaway_created"] is True
    assert first.json()["booking"]["accounting_result"] == ""
    payment = first.json()["booking"]["payment"]
    assert payment["state"] == "queued" and payment["sequence"] == 1
    with django_capture_on_commit_callbacks(execute=True):
        assert post(path, guest(quote)).json()["booking"]["payment"] == payment
    assert len(creates) == len(sends) == Reservation.objects.count() == 1
    assert Reservation.objects.get().guests == 3
    assert Reservation.objects.get().payment_status == "unpaid"
    assert ReservationPaymentRequest.objects.count() == PaymentRequestDelivery.objects.count() == 1
    intent = Reservation.objects.get().booking_intent
    assert intent.billing_country == country and intent.language == language
    assert ReservationPaymentRequest.objects.get().language == language
    assert ManualBookingDraft.objects.get().billing_address == details["billing_address"]
    assert payloads[0].guest_country_code == country and payloads[0].guest_locale == language
    assert payloads[0].guest_city == "Riyadh"
    assert "Synthetic Street 10" in payloads[0].guest_address
    from apps.notifications.models import EmailDelivery

    assert not EmailDelivery.objects.exists()
    assert "guest@example.invalid" not in str(first.json())


@ENABLED
@pytest.mark.parametrize(
    "change",
    [
        {"accepted_total": "0.01"},
        {"currency": "MAD"},
        {"terms_accepted": False},
        {"guest_email": "not-valid"},
    ],
)
def test_confirmation_requires_actual_quote_consent_and_guest_details(monkeypatch, change):
    data, quote, _ = prepared(monkeypatch)
    path = f"/reservations/sama/{data['request_id']}/confirm/"
    result = post(path, {**guest(quote), **change})
    assert result.status_code in (400, 409)
    assert Reservation.objects.count() == 0
    assert ManualBookingDraft.objects.get().sama_confirmation_started_at is None


@ENABLED
def test_ambiguous_provider_result_blocks_all_replays(monkeypatch):
    data, quote, _ = prepared(monkeypatch)
    calls = []

    def uncertain(**kwargs):
        calls.append(1)
        raise TimeoutError("Sensitive provider detail must never escape")

    monkeypatch.setattr(api, "create_manual_booking_in_hostaway", uncertain)
    path = f"/reservations/sama/{data['request_id']}/confirm/"
    first = post(path, guest(quote))
    assert first.json()["code"] == "review_required"
    assert post(path, guest(quote)).json()["code"] == "review_required"
    assert len(calls) == 1 and "Sensitive" not in str(first.json())


def test_owner_form_checks_apartment_capacity_and_preserves_guest_count():
    property_obj = make_property()
    available = make_availability(property_obj)
    values = {
        "property": property_obj.pk,
        "check_in": available.quote.check_in,
        "check_out": available.quote.check_out,
        "guests": 3,
    }
    form = ManualBookingAvailabilityForm(values)
    assert form.is_valid() and form.cleaned_data["guests"] == 3
    assert not ManualBookingAvailabilityForm({**values, "guests": 5}).is_valid()


@ENABLED
def test_link_queue_failure_does_not_duplicate_or_erase_actual_booking(monkeypatch):
    data, quote, _ = prepared(monkeypatch)
    sends = []
    monkeypatch.setattr(
        api,
        "create_manual_booking_in_hostaway",
        lambda **kwargs: create_manual_booking_in_hostaway(
            **kwargs, booking_service=FakeManualHostawayBookingService()
        ),
    )

    def failed(*args):
        sends.append(1)
        raise TimeoutError("Uncertain guest-link queue")

    monkeypatch.setattr(api.guest_payment, "queue_new_link", failed)
    path = f"/reservations/sama/{data['request_id']}/confirm/"
    first = post(path, guest(quote)).json()
    assert first["booking"]["hostaway_created"] is True
    assert first["booking"]["reservation_reference"] == str(
        Reservation.objects.get().hostaway_reservation_id
    )
    assert first["booking"]["payment"]["state"] == "requires_review"
    assert first["booking"]["accounting_result"] == ""
    assert post(path, guest(quote)).json()["code"] == "booked_awaiting_payment"
    assert len(sends) == Reservation.objects.count() == 1


@ENABLED
def test_status_excludes_owner_drafts_not_created_by_sama(monkeypatch):
    data, _, _ = prepared(monkeypatch)
    owner = get_user_model().objects.create_superuser(
        username="owner", email="owner@example.invalid", password="synthetic-only"
    )
    draft = ManualBookingDraft.objects.get()
    draft.created_by = owner
    draft.save(update_fields=["created_by"])
    result = Client().get(f"/reservations/sama/{data['request_id']}/", secure=True, **HEADERS)
    assert result.status_code == 404


@ENABLED
@pytest.mark.parametrize("field", api.guest_payment.BILLING_FIELDS)
def test_address_missing_or_empty_never_starts_booking(monkeypatch, field):
    data, quote, _ = prepared(monkeypatch)
    details = guest(quote)
    details["billing_address"][field] = ""
    result = post(f"/reservations/sama/{data['request_id']}/confirm/", details)
    assert result.status_code == 400
    assert field in result.json()["invalid_fields"]
    assert not Reservation.objects.exists()
    assert ManualBookingDraft.objects.get().sama_confirmation_started_at is None


@ENABLED
@pytest.mark.parametrize("value", ["ZZ", "", "SAUDI", None])
def test_country_is_explicit_not_inferred_from_phone_or_language(monkeypatch, value):
    data, quote, _ = prepared(monkeypatch)
    details = guest(quote)
    details["guest_phone"] = "+966500000000"
    details["guest_language"] = "ar"
    details["billing_address"]["billing_country"] = value
    result = post(f"/reservations/sama/{data['request_id']}/confirm/", details)
    assert result.status_code == 400
    assert not Reservation.objects.exists()


@ENABLED
def test_disabled_central_transport_fails_before_hostaway_without_fallback(monkeypatch, settings):
    data, quote, _ = prepared(monkeypatch)
    settings.WEBSITE_GUEST_MESSAGE_TRANSPORT = "ultramsg"
    result = post(f"/reservations/sama/{data['request_id']}/confirm/", guest(quote))
    assert result.status_code == 503
    assert result.json()["code"] == "guest_payment_link_unavailable"
    assert not Reservation.objects.exists()
    assert ManualBookingDraft.objects.get().sama_confirmation_started_at is None


@ENABLED
def test_old_quote_cannot_be_adopted_and_old_created_stays_are_status_only(monkeypatch):
    data, quote, _ = prepared(monkeypatch)
    draft = ManualBookingDraft.objects.get()
    legacy_data = {key: value for key, value in data.items() if key != "language"}
    original = api.guest_payment.prepare_fingerprint(legacy_data, legacy=True)
    draft.sama_request_fingerprint = original
    draft.save(update_fields=["sama_request_fingerprint"])
    assert post("/reservations/sama/prepare/", legacy_data).json()["booking"]["payment"] is None
    path = f"/reservations/sama/{data['request_id']}/confirm/"
    assert post(path, guest(quote)).json()["code"] == "legacy_booking_requires_admin"
    draft.status = ManualBookingDraft.Status.BOOKED_AWAITING_PAYMENT
    draft.save(update_fields=["status"])
    assert post(path, guest(quote)).json()["code"] == "booked_awaiting_payment"
    draft.refresh_from_db()
    assert draft.sama_request_fingerprint == original
    assert not ReservationPaymentRequest.objects.exists()
    assert not PaymentRequestDelivery.objects.exists()


@ENABLED
def test_duplicate_json_and_unknown_address_fields_are_rejected(monkeypatch):
    import json

    data, quote, _ = prepared(monkeypatch)
    path = f"/reservations/sama/{data['request_id']}/confirm/"
    value = json.dumps(guest(quote))
    value = value[:-1] + ',"terms_accepted":true}'
    assert post(path, value).json()["code"] == "invalid_request"
    details = guest(quote)
    details["billing_address"]["country_from_phone"] = True
    assert post(path, details).json()["code"] == "billing_address_required"
    assert not Reservation.objects.exists()


@ENABLED
def test_language_is_part_of_persisted_prepare_and_cannot_change_at_confirm(monkeypatch):
    data, quote, _ = prepared(monkeypatch, language="fr")
    assert post("/reservations/sama/prepare/", {**data, "language": "ar"}).status_code == 409
    path = f"/reservations/sama/{data['request_id']}/confirm/"
    assert post(path, {**guest(quote), "guest_language": "en"}).status_code == 400
    assert not Reservation.objects.exists()


@ENABLED
def test_new_prepare_requires_language_and_health_exposes_payment_readiness(monkeypatch):
    data, _, _ = prepared(monkeypatch)
    data["request_id"] = str(uuid.uuid4())
    data.pop("language")
    assert post("/reservations/sama/prepare/", data).json()["code"] == "booking_contract_required"
    result = Client().get("/reservations/sama/health/", secure=True, **HEADERS).json()
    assert result["booking_contract"]["guest_payment_links_ready"] is True
    assert "request_accounting_payment" not in result["capabilities"]


@ENABLED
def test_contract_version_is_durable_when_property_display_metadata_changes(monkeypatch):
    prepared(monkeypatch)
    draft = ManualBookingDraft.objects.get()
    fingerprint = draft.sama_request_fingerprint
    draft.property.slug = "renamed-synthetic-property"
    draft.property.save(update_fields=["slug"])
    draft.refresh_from_db()
    assert api.guest_payment.current_contract(draft) == api.guest_payment.VERSION
    assert draft.sama_request_fingerprint == fingerprint


def legacy_created(monkeypatch):
    from decimal import Decimal

    from django.utils import timezone

    from apps.reservations.manual_bookings import finalize_manual_booking_draft
    from apps.reservations.operations_forms import ManualBookingFinalizeForm

    data, quote, _ = prepared(monkeypatch)
    draft = ManualBookingDraft.objects.get()
    draft.sama_request_fingerprint = api.guest_payment.prepare_fingerprint(
        {name: value for name, value in data.items() if name != "language"}, legacy=True
    )
    draft.sama_confirmation_started_at = timezone.now()
    draft.save(update_fields=["sama_request_fingerprint", "sama_confirmation_started_at"])
    details = guest(quote)
    form = ManualBookingFinalizeForm({**details, "final_total_price": quote["total"]}, draft=draft)
    assert form.is_valid(), form.errors
    outcome = finalize_manual_booking_draft(
        draft_id=draft.pk, guest_data=form.cleaned_data, final_total_price=Decimal(quote["total"])
    )
    assert outcome.code == "ready_for_payment"
    result = create_manual_booking_in_hostaway(
        draft_id=draft.pk, booking_service=FakeManualHostawayBookingService()
    )
    reservation = result.reservation
    reservation.is_test = True
    reservation.save(update_fields=["is_test"])
    draft.refresh_from_db()
    body = {
        "operation": "complete_created_payment",
        "contract_version": api.guest_payment.VERSION,
        "billing_address": details["billing_address"],
        "guest_phone": details["guest_phone"],
        "accepted_total": quote["total"],
        "currency": quote["currency"],
        "terms_accepted": True,
    }
    return draft, reservation, body


@ENABLED
def test_explicit_created_completion_never_rebooks_or_resets_and_ignores_old_quote_ttl(
    monkeypatch, django_capture_on_commit_callbacks
):
    from datetime import timedelta

    from django.utils import timezone

    draft, reservation, body = legacy_created(monkeypatch)
    original_fingerprint, fence = draft.sama_request_fingerprint, draft.sama_confirmation_started_at
    draft.expires_at = timezone.now() - timedelta(days=1)
    draft.save(update_fields=["expires_at"])
    sends = []
    monkeypatch.setattr("apps.payments.payment_link_tasks._dispatch", sends.append)
    path = f"/reservations/sama/{draft.sama_request_id}/confirm/"
    assert api.guest_payment.payment_snapshot(draft, reservation) is None
    with django_capture_on_commit_callbacks(execute=True):
        first = post(path, body)
    assert first.status_code == 200, first.json()
    assert first.json()["code"] == "payment_link_requested"
    payment = first.json()["booking"]["payment"]
    assert payment["sequence"] == 1 and payment["state"] == "queued"
    delivery = PaymentRequestDelivery.objects.get()
    delivery.status = "unknown"
    delivery.save(update_fields=["status"])
    with django_capture_on_commit_callbacks(execute=True):
        replay = post(path, body)
    assert replay.json()["code"] == "payment_link_status"
    assert replay.json()["booking"]["payment"]["state"] == "unknown"
    assert (
        len(sends) == Reservation.objects.count() == ReservationPaymentRequest.objects.count() == 1
    )
    draft.refresh_from_db()
    assert draft.sama_request_fingerprint == original_fingerprint
    assert draft.sama_confirmation_started_at == fence
    assert draft.billing_address == body["billing_address"]
    assert AuditLog.objects.filter(action=api.guest_payment.CONTINUATION_ACTION).count() == 1


@ENABLED
@pytest.mark.parametrize("veto", ["phone", "price", "paid", "unknown_attempt", "existing_link"])
def test_created_completion_preserves_old_financial_and_recipient_fences(monkeypatch, veto):
    from apps.payments.models import PaymentAttempt
    from apps.payments.payment_links import issue_request

    draft, reservation, body = legacy_created(monkeypatch)
    if veto == "phone":
        body["guest_phone"] = "+442079460000"
    elif veto == "price":
        body["accepted_total"] = "0.01"
    elif veto == "paid":
        reservation.payment_status = "paid"
        reservation.save(update_fields=["payment_status"])
    elif veto == "unknown_attempt":
        PaymentAttempt.objects.create(
            booking_intent=reservation.booking_intent,
            provider="hyperpay",
            amount=reservation.total_price,
            currency="SAR",
            status="unknown",
            idempotency_key="synthetic-continuation-unknown",
        )
    else:
        issue_request(reservation.pk)
    previous = reservation.payment_requests.count()
    result = post(f"/reservations/sama/{draft.sama_request_id}/confirm/", body)
    assert result.status_code == 409, result.json()
    assert reservation.payment_requests.count() == previous
    assert not PaymentRequestDelivery.objects.exists()
    draft.refresh_from_db()
    assert draft.billing_address == {}
    assert not AuditLog.objects.filter(action=api.guest_payment.CONTINUATION_ACTION).exists()


@ENABLED
@pytest.mark.django_db(transaction=True)
def test_concurrent_explicit_completion_claims_one_original_payment_link(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Real concurrent row-lock behavior is checked on PostgreSQL.")
    draft, reservation, body = legacy_created(monkeypatch)
    path = f"/reservations/sama/{draft.sama_request_id}/confirm/"
    before = (reservation.total_price, reservation.currency, reservation.hostaway_reservation_id)
    sends = []
    monkeypatch.setattr("apps.payments.payment_link_tasks._dispatch", sends.append)
    barrier = Barrier(2)

    def complete():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            result = post(path, body)
            return result.status_code, result.json()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: complete(), range(2)))
    assert all(code == 200 for code, _ in results), results
    assert {result["code"] for _, result in results} == {
        "payment_link_requested",
        "payment_link_status",
    }
    assert len({result["booking"]["payment"]["request_id"] for _, result in results}) == 1
    assert (
        len(sends)
        == ReservationPaymentRequest.objects.count()
        == PaymentRequestDelivery.objects.count()
        == 1
    )
    reservation.refresh_from_db()
    assert before == (
        reservation.total_price,
        reservation.currency,
        reservation.hostaway_reservation_id,
    )
