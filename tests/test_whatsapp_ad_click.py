import json
from datetime import timedelta
from unittest.mock import Mock
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from cryptography.fernet import Fernet
from django.conf import settings as django_settings
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.core import assisted_attribution as aa
from apps.core import whatsapp_ad_click as ads
from apps.core.attribution_models import WhatsAppAdClick
from apps.core.hostaway_purchase_identity import original_pin
from apps.core.models import MarketingEventReceipt, SiteSetting
from apps.reservations.models import HostawayReservationOperation
from tests.test_assisted_attribution import visitor
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings, stay  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]
CLICK = "Synthetic_ads_click-57"


@pytest.fixture(autouse=True)
def enable(settings, monkeypatch):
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
    }
    request.COOKIES["lsa_cookie_consent"] = quote(json.dumps(data))
    return request


@pytest.mark.parametrize("kind", ["gclid", "wbraid", "gbraid"])
def test_first_party_landing_keeps_click_out_of_whatsapp_session_and_snapshot(client, kind):
    SiteSetting.objects.create(whatsapp_url="https://wa.me/966500000000")
    client.cookies["lsa_cookie_consent"] = choice(visitor()).COOKIES["lsa_cookie_consent"]
    resp = client.get("/ar/", {kind: CLICK})
    assert resp.status_code == 200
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


def test_distinct_later_click_conflicts_and_global_duplicate_is_withheld():
    a, b = choice(visitor()), choice(visitor())
    aa.capture(a, {"gclid": CLICK})
    aa.capture(a, {"gclid": CLICK})
    assert WhatsAppAdClick.objects.get().conflicted_at is None
    aa.capture(b, {"gclid": CLICK})
    aa.capture(a, {"wbraid": "Other-Synthetic-Id"})
    assert WhatsAppAdClick.objects.filter(conflicted_at__isnull=False, ciphertext=b"").count() == 2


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
    assert ads.purchase_candidate(booking) == evidence
    assert not MarketingEventReceipt.objects.exists()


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


def test_post_requires_explicit_ads_consent_and_late_capture_cannot_rearm(client):
    endpoint = reverse("marketing:attribution_consent")
    client.cookies["lsa_cookie_consent"] = visitor().COOKIES["lsa_cookie_consent"]
    data = {"page_kind": "home", "wbraid": CLICK}
    assert client.post(endpoint, data).status_code == 200
    assert not WhatsAppAdClick.objects.exists()
    client.cookies["lsa_cookie_consent"] = choice(visitor(), storage=False).COOKIES[
        "lsa_cookie_consent"
    ]
    assert client.post(endpoint, {"page_kind": "home"}).status_code == 200
    client.cookies["lsa_cookie_consent"] = choice(visitor()).COOKIES["lsa_cookie_consent"]
    assert client.post(endpoint, data).status_code == 200
    click = WhatsAppAdClick.objects.get()
    assert click.revoked_at and not click.ciphertext
