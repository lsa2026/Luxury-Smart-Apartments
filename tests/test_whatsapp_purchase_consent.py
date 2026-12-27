import base64
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from django.db import close_old_connections, connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.core import assisted_attribution, whatsapp_ad_click
from apps.core.hostaway_purchase_identity import original_pin
from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import PaidPurchaseIdentity
from apps.core.paid_source_identity import canonical_purchase_fence
from apps.core.whatsapp_admin_purchase import POLICY, admin_purchase
from apps.core.whatsapp_purchase_consent import (
    HEADER,
    REQUEST_DOMAIN,
    REQUEST_HEADER,
    RESPONSE_DOMAIN,
    RESPONSE_HEADER,
    encode_packet,
    sign,
)
from apps.payments.models import OfflinePaymentReceipt
from apps.payments.purchase_receipts import receipt_for
from apps.reservations.manual_bookings import _manual_intent_idempotency_key
from apps.reservations.models import HostawayReservationOperation, ManualBookingDraft
from tests.test_assisted_attribution import visitor
from tests.test_site_paid_purchase import owner, source_settings, stay  # noqa: F401
from tests.test_whatsapp_ad_click import choice, enable, isolated_settings  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]

KEY = bytes.fromhex("47" * 32)
CLICK = "Synthetic_Ads_Click-20261227"


@pytest.fixture
def enabled_current_read(settings):
    starts = timezone.now() - timedelta(minutes=2)
    settings.ADS_WHATSAPP_PURCHASE_EXPORT_FROM = starts.isoformat()
    settings.ADS_WHATSAPP_PURCHASE_CONSENT_KEY = KEY.hex()
    return starts


def booking(*, admin=True, owned=True, offline=False):
    session = choice(visitor())
    assisted_attribution.capture(session, {"gclid": CLICK})
    reference = assisted_attribution.handoff(session)
    reservation, _, attempt = stay(offline=offline)
    intent = reservation.booking_intent
    assisted_attribution.bind_admin(intent.quote, code=reference)
    draft = ManualBookingDraft.objects.get(quote=intent.quote)
    if admin:
        draft.created_by = (
            OfflinePaymentReceipt.objects.get(reservation=reservation).recorded_by
            if offline
            else owner()
        )
        draft.save(update_fields=["created_by"])
        intent.idempotency_key = _manual_intent_idempotency_key(draft)
        intent.save(update_fields=["idempotency_key"])
    else:
        draft.delete()
    pin = original_pin(reservation)
    HostawayReservationOperation.objects.create(
        reservation=reservation,
        hostaway_reservation_id=reservation.hostaway_reservation_id,
        operation_type=HostawayReservationOperation.OperationType.CREATE_RESERVATION,
        idempotency_key=f"synthetic-route2-{reservation.pk}",
        request_fingerprint="a" * 64,
        status=HostawayReservationOperation.Status.SUCCEEDED,
        ads_context={"identity": pin},
    )
    if owned:
        with canonical_purchase_fence(reservation.hostaway_reservation_id) as hostaway_alias:
            PaidPurchaseIdentity.objects.create(
                source_record_id=hostaway_alias,
                order_id=pin["order_id"],
                owner="feed",
                source_basis="site_verified",
                policy_reference=POLICY,
            )
    return session, reservation, attempt, pin


def query(client, keys, *, sent_at=None, signature=None, nonce="c" * 32):
    body = json.dumps(
        {
            "v": 1,
            "keys": keys,
            "nonce": nonce,
            "sent_at": (sent_at or timezone.now()).isoformat(),
        }
    ).encode()
    return client.head(
        reverse("integrations:ads_whatsapp_purchase_consent"),
        headers={
            HEADER: signature or sign(KEY, REQUEST_DOMAIN, body),
            REQUEST_HEADER: encode_packet(body),
        },
    )


def authorization(response):
    packed = response[RESPONSE_HEADER]
    body = base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4))
    assert response[HEADER] == sign(KEY, RESPONSE_DOMAIN, body)
    assert response.content == b""
    return json.loads(body)


def test_admin_owner_and_current_consent_do_not_create_a_browser_receipt(
    client, enabled_current_read
):
    session, reservation, attempt, pin = booking()
    assert reservation.source_type == "direct_website"
    result = admin_purchase(reservation, starts_at=enabled_current_read)
    assert result.order_id == pin["order_id"]
    assert result.value == attempt.amount
    assert result.paid_at == attempt.verified_at
    assert result.currency == attempt.currency
    assert result.click_id == CLICK
    private_body = result.receiver_payload(revision=2)
    assert private_body["delivery_owner"] == "route2"
    assert private_body["payment_basis"] == "site_verified"
    assert private_body["order_id"] == pin["order_id"]
    assert len(private_body["payment_evidence_ref"]) == 64
    assert str(reservation.hostaway_reservation_id) not in json.dumps(private_body)
    response = query(client, sorted([pin["site_alias"], "a" * 64]))
    assert response.status_code == 200
    assert authorization(response)["allowed"] == [pin["site_alias"]]
    assert authorization(response)["nonce"] == "c" * 32
    assert response["Cache-Control"] == "no-store, private"
    assert CLICK not in json.dumps(authorization(response))
    assert pin["order_id"] not in json.dumps(authorization(response))

    assert receipt_for(attempt) is None
    assert not MarketingEventReceipt.objects.exists()

    assisted_attribution.withdraw(session)
    result = query(client, [pin["site_alias"]], nonce="b" * 32)
    assert result.status_code == 200 and authorization(result)["allowed"] == []
    assert not whatsapp_ad_click.WhatsAppAdClick.objects.get().ciphertext
    assert receipt_for(attempt) is None
    assert PaidPurchaseIdentity.objects.count() == 1


@pytest.mark.parametrize("state", ["direct", "not_owned", "bank", "historical", "wrong_intent"])
def test_other_flows_do_not_authorize_route2(client, enabled_current_read, settings, state):
    _, reservation, attempt, pin = booking(
        admin=state != "direct", owned=state not in {"direct", "not_owned"}, offline=state == "bank"
    )
    if state == "historical":
        settings.ADS_WHATSAPP_PURCHASE_EXPORT_FROM = timezone.now().isoformat()
    if state == "wrong_intent":
        reservation.booking_intent.idempotency_key = "wrong-intent"
        reservation.booking_intent.save(update_fields=["idempotency_key"])
    response = query(client, [pin["site_alias"]])
    assert response.status_code == 200
    assert authorization(response)["allowed"] == []
    if state == "direct":
        receipt = receipt_for(attempt)
        assert receipt.object_reference_hash == pin["order_id"] and receipt.status == "prepared"


@pytest.mark.parametrize("status", ["prepared", "emitted"])
def test_preexisting_browser_purchase_is_not_adopted(client, enabled_current_read, status):
    _, reservation, _, pin = booking()
    receipt = MarketingEventReceipt.objects.create(
        event_name="purchase",
        object_type="Reservation",
        object_reference_hash=MarketingEventReceipt.reference_hmac(reservation.public_reference),
        status=status,
    )
    assert authorization(query(client, [pin["site_alias"]]))["allowed"] == []
    receipt.refresh_from_db()
    assert receipt.status == status


def test_refund_or_suspension_prevents_read_time_authorization(client, enabled_current_read):
    _, reservation, attempt, pin = booking()
    assert authorization(query(client, [pin["site_alias"]]))["allowed"] == [pin["site_alias"]]
    attempt.status = "refunded"
    attempt.save(update_fields=["status"])
    assert authorization(query(client, [pin["site_alias"]]))["allowed"] == []


def test_unknown_signature_staleness_duplicates_and_closed_feature_fail_closed(
    client, enabled_current_read, settings
):
    key = "a" * 64
    assert query(client, [key], signature="0" * 64).status_code == 403
    assert query(client, [key], sent_at=timezone.now() - timedelta(seconds=32)).status_code == 400
    assert query(client, [key, key]).status_code == 400
    assert query(client, [key] * 21).status_code == 400
    assert query(client, [key], nonce="not-a-nonce").status_code == 400
    url = reverse("integrations:ads_whatsapp_purchase_consent")
    assert client.post(url, {}, content_type="application/json").status_code == 405
    assert client.head(url, headers={REQUEST_HEADER: "AQ=="}).status_code == 400
    settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED = False
    assert authorization(query(client, [key]))["allowed"] == []
    settings.ADS_WHATSAPP_PURCHASE_CONSENT_KEY = ""
    response = query(client, [key])
    assert response.status_code == 503 and HEADER not in response


@pytest.mark.django_db(transaction=True)
def test_withdrawal_committed_before_final_read_wins(enabled_current_read, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Independent concurrent consent read requires PostgreSQL")
    session, _, _, pin = booking()
    about_to_check = Event()
    withdrawn = Event()
    check_click = whatsapp_ad_click.checked_click

    def wait_then_check(click, *, window_days):
        about_to_check.set()
        assert withdrawn.wait(timeout=6)
        return check_click(click, window_days=window_days)

    def connector_read():
        try:
            return query(Client(), [pin["site_alias"]])
        finally:
            close_old_connections()

    monkeypatch.setattr(whatsapp_ad_click, "checked_click", wait_then_check)
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(connector_read)
        try:
            assert about_to_check.wait(timeout=6)
            assisted_attribution.withdraw(session)
        finally:
            withdrawn.set()
        response = result.result(timeout=6)
    assert response.status_code == 200 and authorization(response)["allowed"] == []
    assert not MarketingEventReceipt.objects.exists()
