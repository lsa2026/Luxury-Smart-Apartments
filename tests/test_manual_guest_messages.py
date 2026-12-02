import copy
import hashlib
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.notifications import manual_guest_source as source
from apps.notifications import manual_guest_transport as transport
from apps.notifications.manual_guest_search import search
from apps.notifications.models import ManualGuestMessage
from apps.properties.models import Property
from apps.reservations.models import Reservation
from apps.reservations.website_template_selector_v2 import content_digest2, digest2, manifests

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def manual_settings(settings):
    settings.OPERATIONS_OWNER_ENFORCEMENT_ENABLED = False
    settings.ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED = True
    settings.SAMA_BOOKING_KEY_SHA256 = hashlib.sha256(b"a" * 64).hexdigest()


@pytest.fixture
def owner():
    return get_user_model().objects.create_superuser(
        "manual-owner", "owner@example.invalid", "test"
    )


@pytest.fixture
def booking():
    Property.objects.create(
        hostaway_listing_id=8001,
        hostaway_listing_map_id=8001,
        slug="manual-unit",
        name_ar="شقة تجريبية",
        name_en="TEST apartment",
        name_fr="Appartement TEST",
        time_zone_name="Asia/Riyadh",
        check_in_time_start=15,
        check_out_time=12,
    )
    return {
        "status": "success",
        "result": {
            "id": 88001234,
            "listingMapId": 8001,
            "channelId": 2002,
            "channelName": "Booking.com",
            "status": "new",
            "arrivalDate": "2026-12-15",
            "departureDate": "2026-12-17",
            "numberOfGuests": 2,
            "currency": "SAR",
            "totalPrice": "1400.00",
            "channelReservationId": "1234567890",
            "guestName": "ضيف تجريبي",
            "guestEmail": "guest@example.invalid",
            "phone": "+16462817246",
            "guestLocale": "fr",
            "creditCardNumber": "NEVER-SAVE",
            "doorCode": "NEVER-SAVE-ACCESS",
        },
    }


@pytest.fixture
def provider(booking):
    client = MagicMock()
    client.get_reservation_invoice_data.side_effect = lambda _: copy.deepcopy(booking)
    return client


@pytest.fixture
def row(owner, provider):
    return source.create(
        SimpleNamespace(user=owner), 88001234, "ar", "house_rules", client=provider
    )


def preview(row):
    packet = source.packet(row)
    bindings, provider = manifests()
    binding = next(
        b
        for b in bindings["templates"]
        if b["name"] == packet["template_ref"] and b["language"] == row.language
    )
    pin = next(
        p
        for p in provider["snapshots"]
        if p["name"] == binding["name"] and p["language"] == row.language
    )
    message = {
        "mode": "template",
        "template_ref": binding["name"],
        "variables": [packet["values"][k] for k in binding["ordered_source_keys"]],
        "components_sha256": pin["components_sha256"],
        "attachment": None,
    }
    value = {
        "contract_version": transport.PREVIEW_VERSION,
        "request_id": str(row.pk),
        "delivery_id": str(row.pk),
        "source_fingerprint": packet["source_fingerprint"],
        "property_evidence_ref": "test-property:" + "a" * 64,
        "language": row.language,
        "message": message,
        "content_digest": content_digest2(row.language, message),
        "body": transport._preview_body(message, row.language),
        "media": None,
        "selection_ref": "test-registry:" + "b" * 64,
        "wire_format_version": transport.WIRE,
    }
    value["preview_ref"] = digest2(
        [
            transport.PREVIEW_VERSION,
            {k: v for k, v in packet.items() if k != "preview_ref"},
            source.authorization(row, current=False),
            value["property_evidence_ref"],
            row.language,
            message,
            value["body"],
            None,
            value["selection_ref"],
            transport.WIRE,
        ]
    )
    return value


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_any_channel_uses_actual_booking_and_does_not_import_reservation(owner, provider, language):
    row = source.create(
        SimpleNamespace(user=owner), 88001234, language, "house_rules", client=provider
    )
    assert row.language == language
    assert row.source_snapshot["recipient_e164"] == "+16462817246"
    assert row.source_snapshot["values"]["booking_platform"] == "Booking.com"
    assert "NEVER-SAVE" not in str(row.source_snapshot)
    assert Reservation.objects.count() == 0
    assert row.confirmed_at is None


def test_independent_new_action_after_read_never_resets_automated_or_original_history(
    row, owner, provider
):
    row.status = "read"
    row.receipt = {"test_prior_signed": True}
    row.save(update_fields=["status", "receipt"])
    new = source.create(SimpleNamespace(user=owner), 88001234, "ar", "house_rules", client=provider)
    row.refresh_from_db()
    assert new.pk != row.pk and new.status == "draft"
    assert row.status == "read" and row.receipt == {"test_prior_signed": True}


def test_preview_packet_and_authority_stable_after_confirmation(row):
    before, auth = source.packet(row), source.authorization(row, current=False)
    row.preview = preview(row)
    row.status = "ready"
    row.save(update_fields=["preview", "status"])
    row.confirmed_at = timezone.now()
    row.status = "pending"
    row.save(update_fields=["confirmed_at", "status"])
    assert {k: v for k, v in source.packet(row).items() if k != "preview_ref"} == {
        k: v for k, v in before.items() if k != "preview_ref"
    }
    assert source.authorization(row, current=False) == auth


@pytest.mark.parametrize(
    "key,value",
    [
        ("phone", "+966501234567"),
        ("guestName", "CHANGED"),
        ("departureDate", "2026-12-18"),
        ("status", "cancelled"),
    ],
)
def test_changed_current_source_blocks_send(row, booking, provider, key, value):
    booking["result"][key] = value
    with pytest.raises(ValidationError):
        source.verify_current(row, client=provider)


def test_revoked_actor_and_expired_preview_are_rejected(row, provider):
    row.requested_by.is_active = False
    row.requested_by.save(update_fields=["is_active"])
    with pytest.raises(ValidationError):
        source.verify_current(row, client=provider)
    row.requested_by.is_active = True
    row.created_at = timezone.now() - timedelta(minutes=16)
    with pytest.raises(ValidationError):
        source.verify_current(row, client=provider)


def test_confirm_twice_enqueues_once_without_lock_across_source_read(row, owner, provider):
    row.preview, row.status = preview(row), "ready"
    row.save(update_fields=["preview", "status"])
    with (
        patch.object(source, "current_snapshot", return_value=row.source_snapshot),
        patch("apps.notifications.tasks.send_manual_guest_message_task.delay") as delay,
    ):
        with pytest.MonkeyPatch.context():
            from django.db import connection
            from django.test.utils import CaptureQueriesContext

            with CaptureQueriesContext(connection):
                with patch(
                    "django.db.transaction.on_commit", side_effect=lambda callback: callback()
                ):
                    transport.confirm(row.pk, SimpleNamespace(user=owner))
                    transport.confirm(row.pk, SimpleNamespace(user=owner))
    assert delay.call_count == 1
    row.refresh_from_db()
    assert row.confirmed_at and row.status == "pending"


def test_manual_preview_has_no_claim_and_matches_real_template(row):
    value = preview(row)
    assert transport.checked_preview(row, value) == value
    assert row.status == "draft" and not row.confirmed_at
    assert "ضيف تجريبي" in value["body"]


def test_preview_network_failure_remains_unconfirmed_and_has_a_clear_error(row):
    import httpx

    with (
        patch.object(source, "verify_current"),
        patch.object(transport, "call", side_effect=httpx.ReadTimeout("synthetic")),
    ):
        with pytest.raises(ValidationError):
            transport.prepare(row.pk)
    row.refresh_from_db()
    assert row.status == "draft" and row.confirmed_at is None and row.preview == {}


@pytest.mark.parametrize("part", ["body", "content_digest", "source_fingerprint", "preview_ref"])
def test_preview_tamper_rejected(row, part):
    value = preview(row)
    value[part] = "changed"
    with pytest.raises(ValidationError):
        transport.checked_preview(row, value)


def test_source_capability_bound_and_preview_not_confirmed(row, provider):
    token = source.capability(row)
    assert source.bootstrap(str(row.pk), token).pk == row.pk
    with patch.object(source, "current_snapshot", return_value=row.source_snapshot):
        doc = source.document(row)
    assert doc["action_state"] == "preview" and len(doc["packet"]) == 13
    assert len(doc["authorization"]) == 9
    with pytest.raises((ValidationError, ManualGuestMessage.DoesNotExist)):
        source.bootstrap(str(uuid.uuid4()), token)


def test_disabled_manual_does_not_enable_invoices(row, settings):
    settings.ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED = False
    with pytest.raises(ValidationError):
        source.authorization(row)
    assert settings.ADMIN_INVOICE_YCLOUD_ENABLED is False
    assert settings.SAMA_INVOICE_YCLOUD_ENABLED is False


def test_unknown_admission_not_reposted(row):
    row.status, row.confirmed_at, row.preview = "pending", timezone.now(), preview(row)
    row.save(update_fields=["status", "confirmed_at", "preview"])
    with (
        patch.object(source, "verify_current"),
        patch.object(transport, "call", side_effect=TimeoutError) as call,
    ):
        assert transport.deliver(row.pk) == "unknown"
        assert transport.deliver(row.pk) == "unknown"
    assert call.call_count == 1


def test_search_pages_are_explicit_and_no_false_exhaustion(provider, booking):
    raw = booking["result"]
    provider.invoice_search_page.return_value = [{**raw, "id": 90000 + n} for n in range(50)]
    rows, cursor = search(provider, query="تجريبي")
    assert len(rows) == 50 and cursor == 90049
    assert provider.invoice_search_page.call_count == 1
    assert all("phone" not in r and "guest_email" not in r for r in rows)


@pytest.mark.parametrize(
    "route", ["guest_messages", "guest_message_compose", "guest_message_detail"]
)
def test_public_cannot_open_manual_messages(client, row, route):
    kwargs = (
        {"hostaway_id": 88001234}
        if route.endswith("compose")
        else {"request_id": row.pk}
        if route.endswith("detail")
        else {}
    )
    response = client.get(reverse("notifications:" + route, kwargs=kwargs))
    assert response.status_code in {302, 403}


def test_source_requires_existing_sama_bearer_and_strict_shape(client, row):
    url = reverse("reservations:sama_admin_guest_message_source")
    data = {
        "request_id": str(row.pk),
        "source_capability": source.capability(row),
        "read_mode": "document",
    }
    assert client.post(url, data, content_type="application/json", secure=True).status_code == 401
    with patch.object(source, "current_snapshot", return_value=row.source_snapshot):
        result = client.post(
            url,
            data,
            content_type="application/json",
            secure=True,
            HTTP_AUTHORIZATION="Bearer " + "a" * 64,
        )
    assert result.status_code == 200 and result.json()["action_state"] == "preview"
    data["send"] = True
    assert (
        client.post(
            url,
            data,
            content_type="application/json",
            secure=True,
            HTTP_AUTHORIZATION="Bearer " + "a" * 64,
        ).status_code
        == 409
    )


def test_emit_synthetic_source_fixtures(owner, provider):
    import json
    import os
    from pathlib import Path

    target = os.environ.get("MANUAL_GUEST_FIXTURE_OUT")
    if not target:
        pytest.skip("Optional local peer fixture export")
    values = []
    for language in ("ar", "en", "fr"):
        for purpose in ("house_rules", "checkin_guide", "loyalty_invitation"):
            row = source.create(
                SimpleNamespace(user=owner), 88001234, language, purpose, client=provider
            )
            with patch.object(source, "current_snapshot", return_value=row.source_snapshot):
                values.append(source.document(row))
    Path(target).write_text(
        json.dumps(
            {"synthetic": True, "source": "actual_Django_builders", "documents": values},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def receipt(row, *, state="sent", at=None, **changes):
    at = int(timezone.now().timestamp()) if at is None else at
    packet = source.packet(row)
    value = {
        "contract": "sma19_admin_guest_message_receipt_v1",
        "transport": "ycloud",
        "request_id": str(row.pk),
        "delivery_id": str(row.pk),
        "booking_ref": packet["booking_ref"],
        "source_fingerprint": packet["source_fingerprint"],
        "recipient_sha256": source.digest_phone(row.source_snapshot["recipient_e164"]),
        "language": row.language,
        "purpose": row.purpose,
        "content_digest": row.preview["content_digest"],
        "preview_ref": row.preview["preview_ref"],
        "property_evidence_ref": row.preview["property_evidence_ref"],
        "wire_format_version": transport.WIRE,
        "outbox_id": "00000000-0000-4000-8000-000000000001",
        "attempts_claimed": 1,
        "claimed_at": row.created_at.isoformat(),
        "outcome": "accepted",
        "state": state,
        "failure_observed": False,
        "provider_message_id": "synthetic-message",
        "wamid": "wamid.synthetic",
        "business_sender": "+15550000001",
        "waba_id": manifests()[1]["waba_id"],
        "phone_id": "synthetic-phone",
        "receipt_evidence_ref": "synthetic-signed:" + state,
        "observed_at": timezone.now().isoformat(),
        "send_success": True,
        "status_timestamps": {
            key: at if key == state else None for key in ("sent", "delivered", "read", "failed")
        },
        "failure_evidence_ref": None,
    }
    value.update(changes)
    return value


@pytest.fixture
def confirmed(row):
    row.preview = preview(row)
    row.status, row.confirmed_at = "pending", timezone.now()
    row.save(update_fields=["preview", "status", "confirmed_at"])
    return row


def test_signed_chronology_preserves_read_and_late_failure(confirmed):
    row = confirmed
    now = int(timezone.now().timestamp())
    transport.record_proof(row.pk, receipt(row, state="sent", at=now))
    failure = receipt(
        row,
        state="rejected",
        outcome="rejected",
        send_success=False,
        failure_observed=True,
        failure_evidence_ref="synthetic-failure",
        status_timestamps={
            "sent": None,
            "delivered": None,
            "read": None,
            "failed": now,
        },
    )
    transport.record_proof(row.pk, failure)
    row.refresh_from_db()
    assert row.status == "rejected" and row.receipt["send_success"]
    transport.record_proof(row.pk, receipt(row, state="read", at=now))
    transport.record_proof(row.pk, failure)
    row.refresh_from_db()
    assert row.status == "read" and row.receipt["failure_observed"]


@pytest.mark.parametrize(
    "field",
    [
        "request_id",
        "recipient_sha256",
        "content_digest",
        "source_fingerprint",
        "preview_ref",
        "waba_id",
    ],
)
def test_receipt_cannot_cross_identity_or_account(confirmed, field):
    proof = receipt(confirmed)
    proof[field] = "different"
    with pytest.raises(ValidationError):
        transport.record_proof(confirmed.pk, proof)


def test_api_acceptance_is_not_send_success(confirmed):
    proof = receipt(
        confirmed,
        state="accepted",
        send_success=False,
        status_timestamps={key: None for key in ("sent", "delivered", "read", "failed")},
    )
    transport.record_proof(confirmed.pk, proof)
    confirmed.refresh_from_db()
    assert confirmed.status == "accepted" and not confirmed.receipt["send_success"]


def test_http_confirm_needs_csrf_and_exact_confirmation(owner, confirmed):
    from django.test import Client

    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)
    url = reverse("notifications:guest_message_detail", args=[confirmed.pk])
    with patch.object(transport, "confirm") as send:
        assert client.post(url, {"action": "send", "confirm": "yes"}).status_code == 403
    send.assert_not_called()


def test_manual_history_has_older_pages_and_preview_is_html_escaped(client, row, owner):
    rows = [
        ManualGuestMessage(
            requested_by=owner,
            hostaway_reservation_id=row.hostaway_reservation_id,
            language="ar",
            purpose="house_rules",
            status="ready",
            authority=row.authority,
            source_snapshot=row.source_snapshot,
            source_fingerprint=row.source_fingerprint,
        )
        for _ in range(51)
    ]
    ManualGuestMessage.objects.bulk_create(rows)
    client.force_login(owner)
    page = client.get(reverse("notifications:guest_messages"), {"page": 2})
    assert page.status_code == 200 and page.context["recent"].number == 2
    assert len(page.context["recent"]) == 1
    row.preview = {**preview(row), "body": "<script>must-be-escaped</script>"}
    row.status = "ready"
    row.save(update_fields=["preview", "status"])
    detail = client.get(reverse("notifications:guest_message_detail", args=[row.pk]))
    html = detail.content.decode()
    assert "&lt;script&gt;must-be-escaped&lt;/script&gt;" in html
    assert "<script>must-be-escaped</script>" not in html


def test_history_display_names_use_owner_labels_grant_and_profile_without_emails(
    django_assert_num_queries,
):
    from apps.accounts.models import OperationsManager
    from apps.notifications.manual_guest_presentation import manager_names

    User = get_user_model()
    users = [
        User(pk=1, email="SAEED@luxurysmartapartments.com"),
        User(pk=2, email="3luool@gmail.com"),
        User(pk=3, email="manager@example.invalid", first_name="محمد"),
        User(pk=4, email="profile@example.invalid", first_name="نورة"),
        User(pk=5, email="unnamed@example.invalid"),
    ]
    OperationsManager.objects.create(email="manager@example.invalid", display_name="خالد")
    with django_assert_num_queries(1):
        names = manager_names(users)
    assert names == {1: "سعيد", 2: "علي", 3: "خالد", 4: "نورة", 5: "مدير الموقع"}


def test_delegated_manager_has_service_access_and_current_revocation_is_immediate(row):
    from apps.accounts.models import OperationsManager
    from tests.test_operations_users import MANAGER, login_manager

    grant = OperationsManager.objects.create(email=MANAGER)
    user, client = login_manager()
    assert client.get(reverse("notifications:guest_messages")).status_code == 200
    grant.is_enabled = False
    grant.save(update_fields=["is_enabled"])
    assert client.get(reverse("notifications:guest_messages")).status_code == 403
    assert not user.is_superuser


@pytest.mark.django_db(transaction=True)
def test_concurrent_confirmation_has_one_durable_handoff(row, owner):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Row lock verification requires PostgreSQL")
    row.preview, row.status = preview(row), "ready"
    row.save(update_fields=["preview", "status"])

    def submit():
        close_old_connections()
        try:
            return transport.confirm(row.pk, SimpleNamespace(user=owner)).pk
        finally:
            close_old_connections()

    with (
        patch.object(source, "current_snapshot", return_value=row.source_snapshot),
        patch("apps.notifications.tasks.send_manual_guest_message_task.delay") as delay,
    ):
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: submit(), range(2)))
    assert ids == [row.pk, row.pk] and delay.call_count == 1
