import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from django.conf import settings as django_settings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, connections
from django.urls import reverse
from django.utils import timezone

from apps.core import assisted_attribution as aa
from apps.core import whatsapp_ad_click as ads
from apps.core.attribution_models import BookingAttribution, WhatsAppAdClick
from apps.core.hostaway_purchase_identity import original_pin
from apps.core.models import MarketingEventReceipt, SiteSetting
from apps.core.payment_log_filter import PaymentCapabilityFilter
from apps.integrations.tasks import expire_booking_objects_task
from apps.reservations.models import BookingQuote, HostawayReservationOperation
from tests.test_assisted_attribution import visitor
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings, stay  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]
CLICK = "Synthetic_ads_click-57"


@pytest.fixture(autouse=True)
def enable(settings, monkeypatch):
    settings.ADS_WHATSAPP_CLICK_CONSENT_ENABLED = True
    settings.ADS_WHATSAPP_CLICK_CAPTURE_ENABLED = True
    settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED = True
    settings.ADS_WHATSAPP_CLICK_PURCHASE_WINDOW_DAYS = 30
    settings.ADS_WHATSAPP_CLICK_KEY = Fernet.generate_key().decode()
    monkeypatch.setattr(
        "httpx.Client.request", Mock(side_effect=AssertionError("no external network in fixture"))
    )


def choice(request, *, storage=True, user_data=True, version=1):
    data = {
        "version": django_settings.COOKIE_CONSENT_VERSION,
        "analytics": True,
        "marketing": True,
        "timestamp": timezone.now().isoformat(),
        "ad_storage": storage,
        "ad_user_data": user_data,
        "whatsappClickConsentVersion": version,
        "whatsappClickConsentAt": timezone.now().isoformat(),
    }
    request.COOKIES["lsa_cookie_consent"] = quote(json.dumps(data))
    return request


@pytest.mark.parametrize("kind", ["gclid", "wbraid", "gbraid"])
def test_first_party_landing_keeps_click_out_of_whatsapp_session_and_snapshot(client, kind):
    SiteSetting.objects.create(whatsapp_url="https://wa.me/966500000000")
    client.cookies["lsa_cookie_consent"] = choice(visitor()).COOKIES["lsa_cookie_consent"]
    resp = client.get("/ar/", {kind: CLICK})
    assert resp.status_code == 200
    assert resp["Referrer-Policy"] == "no-referrer"
    assert CLICK not in resp.content.decode()
    assert CLICK not in json.dumps(client.session[aa.SESSION_KEY])
    row = WhatsAppAdClick.objects.get()
    assert row.kind == kind and CLICK.encode() not in bytes(row.ciphertext)
    assert row.captured_at < row.expires_at <= row.captured_at + ads.CLICK_TTL

    redirect = client.get(reverse("marketing:whatsapp_transition"), {"language": "ar"})
    message = parse_qs(urlsplit(redirect.url).query)["text"][0]
    assert CLICK not in redirect.url and CLICK not in message
    reference = message.split("LSA-")[1].strip()
    handoff = aa.lookup("LSA-" + reference)
    assert handoff.journey_hash == row.journey_hash
    assert CLICK not in json.dumps(handoff.snapshot)


@pytest.mark.parametrize("denied", ["legacy", "storage", "user_data", "staff", "feature", "key"])
def test_unproven_permission_never_creates_a_click_row(settings, denied):
    r = visitor(staff=denied == "staff")
    if denied != "legacy":
        choice(r, storage=denied != "storage", user_data=denied != "user_data")
    if denied == "feature":
        settings.ADS_WHATSAPP_CLICK_CAPTURE_ENABLED = False
    if denied == "key":
        settings.ADS_WHATSAPP_CLICK_KEY = "misconfigured"
    aa.capture(r, {"gclid": CLICK})
    assert not WhatsAppAdClick.objects.exists()


def test_conflicting_landing_destroys_click_and_never_reenables_it():
    r = choice(visitor())
    aa.capture(r, {"gclid": CLICK, "wbraid": "Synthetic-other-click"})
    click = WhatsAppAdClick.objects.get()
    assert click.conflicted_at and not click.ciphertext
    aa.capture(r, {"gclid": CLICK})
    click.refresh_from_db()
    assert click.conflicted_at and not click.ciphertext


def test_distinct_later_click_conflicts_only_in_its_own_journey():
    a, b = choice(visitor()), choice(visitor())
    aa.capture(a, {"gclid": CLICK})
    aa.capture(a, {"gclid": CLICK})
    assert WhatsAppAdClick.objects.get().conflicted_at is None
    aa.capture(b, {"gclid": CLICK})
    assert WhatsAppAdClick.objects.filter(conflicted_at__isnull=True).count() == 2
    aa.capture(a, {"wbraid": "Other-Synthetic-Id"})
    assert WhatsAppAdClick.objects.filter(conflicted_at__isnull=False, ciphertext=b"").count() == 1
    assert WhatsAppAdClick.objects.get(conflicted_at__isnull=True).ciphertext


def candidate_fixture(*, offline=False):
    r = choice(visitor())
    aa.capture(r, {"gclid": CLICK})
    ref = aa.handoff(r)
    booking, _, attempt = stay(offline=offline)
    aa.bind_admin(booking.booking_intent.quote, code=ref)
    pin = original_pin(booking)
    HostawayReservationOperation.objects.create(
        reservation=booking,
        operation_type=HostawayReservationOperation.OperationType.BUSINESS_METADATA,
        idempotency_key="synthetic-order-purchase",
        request_fingerprint="synthetic-order-purchase",
        ads_context={"identity": pin},
    )
    return r, ref, booking, attempt, pin


def test_verified_card_purchase_reads_same_existing_order_repeatedly_without_sending():
    _, ref, booking, attempt, pin = candidate_fixture()
    evidence = ads.purchase_candidate(booking)
    assert evidence is not None
    assert evidence.order_id == pin["order_id"] and evidence.site_alias == pin["site_alias"]
    assert evidence.click_id == CLICK and evidence.paid_at == attempt.verified_at
    assert evidence.value == booking.total_price and evidence.currency == booking.currency
    assert CLICK not in repr(evidence) and ref not in repr(evidence)
    wire = evidence.receiver_payload(revision=1)
    again = ads.purchase_candidate(booking).receiver_payload(revision=1)
    assert again.pop("consent_checked_at") >= wire.pop("consent_checked_at")
    assert again == wire
    assert wire["order_id"] == pin["order_id"] and wire["value"] == "1250.00"
    assert wire["ad_storage"] is True and wire["ad_user_data"] is True
    assert len(wire["consent_ref"]) == 64 and CLICK == wire["click_id"]
    assert ref not in json.dumps(wire)
    assert not MarketingEventReceipt.objects.exists()


def test_withdrawal_blocks_previously_qualified_paid_booking():
    _, ref, booking, _, _ = candidate_fixture()
    assert ads.purchase_candidate(booking) is not None
    handoff = aa.lookup(ref)
    ads.revoke(handoff.journey_hash, explicit=True)
    assert ads.purchase_candidate(booking) is None
    assert aa.lookup(ref).binding.quote_id == booking.booking_intent.quote_id


@pytest.mark.parametrize("reason", ["not_paid", "refunded", "test", "expired", "bad_blob", "off"])
def test_invalid_candidate_is_withheld(settings, reason):
    _, _, booking, attempt, _ = candidate_fixture()
    if reason in {"not_paid", "refunded"}:
        attempt.status = "pending" if reason == "not_paid" else "refunded"
        attempt.save(update_fields=["status"])
    elif reason == "test":
        booking.is_test = True
    elif reason == "expired":
        WhatsAppAdClick.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        call_command("purge_expired_whatsapp_ad_clicks")
        assert not WhatsAppAdClick.objects.exists()
    elif reason == "bad_blob":
        cipher = Fernet(settings.ADS_WHATSAPP_CLICK_KEY)
        WhatsAppAdClick.objects.update(ciphertext=cipher.encrypt(b"Other-Synthetic-Id"))
    elif reason == "off":
        settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED = False
    assert ads.purchase_candidate(booking) is None


def test_offline_receipt_cannot_qualify_and_full_withdrawal_removes_ciphertext():
    r, _, booking, _, _ = candidate_fixture(offline=True)
    assert ads.purchase_candidate(booking) is None
    aa.withdraw(r)
    click = WhatsAppAdClick.objects.get()
    assert click.revoked_at and not click.ciphertext


def test_ad_withdrawal_keeps_basic_inquiry_without_click(client):
    client.cookies["lsa_cookie_consent"] = choice(visitor()).COOKIES["lsa_cookie_consent"]
    client.get("/ar/", {"gclid": CLICK})
    client.cookies["lsa_cookie_consent"] = choice(visitor(), user_data=False).COOKIES[
        "lsa_cookie_consent"
    ]
    response = client.post(reverse("marketing:attribution_consent"), {"page_kind": "home"})
    assert response.status_code == 200
    click = WhatsAppAdClick.objects.get()
    assert click.revoked_at and not click.ciphertext
    assert aa.SESSION_KEY in client.session


def test_optional_choice_is_rendered_without_preselection_and_can_stay_hidden(client, settings):
    settings.COOKIE_CONSENT_ENABLED = True
    response = client.get("/ar/").content.decode()
    assert '<input type="checkbox" data-consent-whatsapp-click>' in response
    settings.ADS_WHATSAPP_CLICK_CONSENT_ENABLED = False
    assert "data-consent-whatsapp-click" not in client.get("/ar/").content.decode()


def test_landing_ids_are_redacted_in_request_logging():
    log = logging.LogRecord(
        "gunicorn.access",
        logging.INFO,
        "",
        0,
        '"GET /ar/?gclid=%s&wbraid=%s&gbraid=%s&page=2 HTTP/1.1" 200',
        (CLICK, CLICK, CLICK),
        None,
    )
    PaymentCapabilityFilter().filter(log)
    assert CLICK not in log.getMessage()
    assert log.getMessage().count("[redacted]") == 3
    assert "page=2 HTTP/1.1" in log.getMessage()


def test_existing_expiration_task_removes_expired_clicks_without_export(settings):
    settings.ADS_WHATSAPP_CLICK_RETENTION_ENABLED = True
    settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED = False
    request = choice(visitor())
    aa.capture(request, {"gclid": CLICK})
    aa.capture(choice(visitor()), {"wbraid": "Synthetic-fresh"})
    WhatsAppAdClick.objects.filter(kind="gclid").update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    settings.ADS_WHATSAPP_CLICK_CAPTURE_ENABLED = False
    assert expire_booking_objects_task.run()["expired_whatsapp_clicks"] == 1
    assert WhatsAppAdClick.objects.get().kind == "wbraid"


def test_post_requires_explicit_ads_consent_and_late_capture_cannot_rearm(client):
    endpoint = reverse("marketing:attribution_consent")
    client.cookies["lsa_cookie_consent"] = visitor().COOKIES["lsa_cookie_consent"]
    data = {"page_kind": "home", "wbraid": CLICK}
    assert client.post(endpoint, data).status_code == 200
    assert not WhatsAppAdClick.objects.exists()
    earlier_grant = choice(visitor()).COOKIES["lsa_cookie_consent"]
    client.cookies["lsa_cookie_consent"] = choice(visitor(), storage=False).COOKIES[
        "lsa_cookie_consent"
    ]
    assert client.post(endpoint, {"page_kind": "home"}).status_code == 200
    client.cookies["lsa_cookie_consent"] = earlier_grant
    assert client.post(endpoint, data).status_code == 200
    click = WhatsAppAdClick.objects.get()
    assert click.revoked_at and not click.ciphertext
    client.cookies["lsa_cookie_consent"] = choice(visitor()).COOKIES["lsa_cookie_consent"]
    assert client.post(endpoint, data).status_code == 200
    click.refresh_from_db()
    assert click.revoked_at is None and click.ciphertext and click.consent_granted_at


@pytest.mark.django_db(transaction=True)
def test_postgres_one_browser_reference_under_concurrent_reference_binding():
    if connection.vendor != "postgresql":
        pytest.skip("Row lock and unique constraint interop require PostgreSQL")
    request = choice(visitor())
    aa.capture(request, {"gclid": CLICK})
    with ThreadPoolExecutor(max_workers=2) as pool:

        def issue_reference():
            try:
                return aa.handoff(request)
            finally:
                connections.close_all()

        first_issue = pool.submit(issue_reference)
        second_issue = pool.submit(issue_reference)
        first_reference = first_issue.result(timeout=20)
        second_reference = second_issue.result(timeout=20)
    assert first_reference and first_reference == second_reference
    reservation, _, _ = stay(offline=True)
    original_quote = reservation.booking_intent.quote
    second_quote = BookingQuote.objects.get(pk=original_quote.pk)
    second_quote.pk = uuid4()
    second_quote.save(force_insert=True)
    simultaneous = Barrier(2, timeout=10)

    def bind(quote_id, code):
        try:
            anchor = BookingQuote.objects.get(pk=quote_id)
            simultaneous.wait()
            aa.bind_admin(anchor, code=code)
            return "linked"
        except ValidationError:
            return "reference_in_use"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(bind, original_quote.pk, first_reference)
        second = pool.submit(bind, second_quote.pk, second_reference)
        outcomes = sorted([first.result(timeout=20), second.result(timeout=20)])
    assert outcomes == ["linked", "reference_in_use"]
    click = WhatsAppAdClick.objects.get()
    assert click.booking_id
    assert WhatsAppAdClick.objects.filter(booking__isnull=False).count() == 1
    assert BookingAttribution.objects.filter(handoff__isnull=False).count() == 1


@pytest.mark.django_db(transaction=True)
def test_postgres_shared_wbraid_can_link_independently_and_withdraw_once():
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent click capture requires PostgreSQL")
    requests = [choice(visitor()), choice(visitor())]
    concurrent_landing = Barrier(2, timeout=10)

    def land(request):
        try:
            concurrent_landing.wait()
            assert aa.capture(request, {"wbraid": CLICK})
            return aa.handoff(request)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(land, request) for request in requests]
        refs = [result.result(timeout=20) for result in results]
    assert all(refs) and refs[0] != refs[1]
    assert [aa.handoff(request) for request in requests] == refs

    reservation, _, _ = stay(offline=True)
    original_quote = reservation.booking_intent.quote
    second_quote = BookingQuote.objects.get(pk=original_quote.pk)
    second_quote.pk = uuid4()
    second_quote.save(force_insert=True)
    bindings = [
        aa.bind_admin(quote, code=code)
        for quote, code in zip((original_quote, second_quote), refs, strict=True)
    ]
    first, second = [WhatsAppAdClick.objects.get(booking=binding) for binding in bindings]
    assert first.click_digest == second.click_digest and first.ciphertext != second.ciphertext
    aa.withdraw(requests[0])
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.revoked_at and not first.ciphertext
    assert second.revoked_at is None and second.ciphertext
    assert aa.lookup(refs[1]).binding == bindings[1]
