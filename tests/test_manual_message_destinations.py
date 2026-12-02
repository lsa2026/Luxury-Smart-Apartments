from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.notifications import manual_guest_source as source
from apps.notifications import manual_guest_transport as transport
from apps.notifications.manual_guest_forms import MessageComposeForm
from apps.notifications.models import EmailDelivery
from apps.notifications.services.email import send_queued_email
from tests import test_manual_guest_messages as legacy

pytestmark = pytest.mark.django_db
booking = legacy.booking
owner = legacy.owner
provider = legacy.provider
manual_settings = legacy.manual_settings
preview = legacy.preview


@pytest.fixture(autouse=True)
def mail_enabled(settings):
    settings.EMAIL_DELIVERY_ENABLED = True


def destination(channel="email", phone=None, email="relative@example.invalid"):
    return {"version": 1, "channel": channel, "phone": phone, "email": email}


def make_row(owner, provider, selected):
    return source.create(
        SimpleNamespace(user=owner),
        88001234,
        "fr",
        "house_rules",
        client=provider,
        destination=selected,
    )


def ready(row):
    row.preview, row.status = preview(row), "ready"
    row.save()
    return row


@pytest.mark.parametrize(
    "field,value", [("phone", "+12025550123"), ("guestEmail", "changed@example.invalid")]
)
def test_alternate_phone_is_action_only_and_original_contact_still_guarded(
    owner, provider, booking, field, value
):
    original = booking["result"]["phone"]
    row = make_row(owner, provider, destination("whatsapp", "+33612345678", None))
    assert row.source_snapshot["recipient_e164"] == "+33612345678"
    assert row.source_snapshot["booking_recipient_e164"] == original
    assert source.verify_current(row, client=provider)
    booking["result"][field] = value
    with pytest.raises(ValidationError):
        source.verify_current(row, client=provider)
    assert row.source_snapshot["recipient_e164"] == "+33612345678"
    assert not provider.put.called


def test_email_without_booking_phone_uses_typed_binding_and_no_fabricated_phone(
    owner, provider, booking
):
    booking["result"]["phone"] = ""
    row = make_row(owner, provider, destination())
    with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
        document = source.document(row)
    assert len(document) == 7 and document["contract_version"].endswith("-2")
    assert document["delivery_channel"] == "email" and document["recipient_e164"] is None
    assert document["recipient_email"] == "relative@example.invalid"
    assert source.recipient_digest(row) != source.digest_phone("relative@example.invalid")


def test_target_is_immutable_and_email_cannot_import_whatsapp_proof(owner, provider):
    row = make_row(owner, provider, destination())
    with pytest.raises(ValidationError):
        transport.record_proof(row.pk, {})
    row.source_snapshot["manual_destination"]["email"] = "changed@example.invalid"
    with pytest.raises(ValidationError):
        row.save()


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_detected_language_is_initial_and_can_be_overridden(
    client, owner, provider, booking, language
):
    booking["result"]["guestLocale"] = language + "_XX"
    booking["result"]["channelReservationId"] = "LONG-REFERENCE-NOT-FOR-ADMIN"
    client.force_login(owner)
    with patch("apps.notifications.manual_guest_views.HostawayClient") as hostaway:
        hostaway.return_value.__enter__.return_value = provider
        response = client.get(reverse("notifications:guest_message_compose", args=[88001234]))
    assert response.status_code == 200
    assert response.context["form"].initial["language"] == language
    assert "LONG-REFERENCE-NOT-FOR-ADMIN" not in response.content.decode()
    assert "لغة الضيف في الحجز" in response.content.decode()
    form = MessageComposeForm(
        {
            "hostaway_id": 88001234,
            "purpose": "house_rules",
            "language": "en",
            "channel": "email",
            "recipient_email": "Other@Example.invalid",
        }
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["language"] == "en"
    assert form.cleaned_data["destination"]["email"] == "other@example.invalid"


@pytest.mark.parametrize("accepted", [True, False])
def test_email_one_shot_branded_smtp_and_unknown_never_reposts(owner, provider, settings, accepted):
    settings.EMAIL_DELIVERY_ENABLED = True
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    row = ready(make_row(owner, provider, destination()))
    with (
        patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider),
        patch(
            "apps.notifications.manual_guest_transport.call", side_effect=lambda r, op: preview(r)
        ) as carrier,
    ):
        transport.confirm(row.pk, SimpleNamespace(user=owner))
        if accepted:
            assert transport.deliver(row.pk) == "accepted"
        else:
            with patch("django.core.mail.EmailMultiAlternatives.send", side_effect=TimeoutError):
                assert transport.deliver(row.pk) == "unknown"
        transport.deliver(row.pk)
    assert all(call.args[1] == "preview" for call in carrier.call_args_list)
    delivery = EmailDelivery.objects.get(message_type="manual_guest_message")
    assert delivery.attempt_count == 1
    assert send_queued_email(delivery.pk).sent is False
    if accepted:
        assert len(mail.outbox) == 1 and mail.outbox[0].to == ["relative@example.invalid"]
        assert "max-width:600px" in mail.outbox[0].alternatives[0][0]
        assert row.preview["body"] in mail.outbox[0].body
    else:
        assert delivery.last_error_code == "manual_email_outcome_unknown"


def test_bad_recipient_and_cross_channel_values_are_rejected():
    form = MessageComposeForm(
        {
            "hostaway_id": 1,
            "purpose": "house_rules",
            "language": "ar",
            "channel": "email",
            "recipient_email": "bad\r\nBcc:x@y.test",
        }
    )
    assert not form.is_valid()
    with pytest.raises(ValidationError):
        source.apply_destination(
            {"recipient_e164": "+16462817246"}, destination("email", "+33612345678")
        )


def test_authenticated_source_v2_and_unused_field_validation(client, owner, provider):
    row = make_row(owner, provider, destination())
    with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
        result = client.post(
            reverse("reservations:sama_admin_guest_message_source"),
            {
                "request_id": str(row.pk),
                "source_capability": source.capability(row),
                "read_mode": "document",
            },
            content_type="application/json",
            secure=True,
            HTTP_AUTHORIZATION="Bearer " + "a" * 64,
        )
    assert result.status_code == 200 and result.json()["delivery_channel"] == "email"
    form = MessageComposeForm(
        {
            "hostaway_id": 1,
            "purpose": "house_rules",
            "language": "ar",
            "channel": "whatsapp",
            "recipient_email": "unused-invalid",
        }
    )
    assert form.is_valid(), form.errors


def test_changed_property_preview_rejects_email_before_smtp(owner, provider):
    row = ready(make_row(owner, provider, destination()))
    row.status, row.confirmed_at = "pending", source.timezone.now()
    row.save()
    with (
        patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider),
        patch(
            "apps.notifications.manual_guest_email.verify_preview",
            side_effect=ValidationError("changed"),
        ),
        patch("django.core.mail.EmailMultiAlternatives.send") as smtp,
    ):
        assert transport.deliver(row.pk) == "rejected"
    smtp.assert_not_called()
    assert not EmailDelivery.objects.exists()


def test_emit_destination_peer_fixtures(owner, provider, booking):
    import json
    import os
    from pathlib import Path

    output = os.environ.get("MANUAL_DESTINATION_FIXTURES")
    if not output:
        pytest.skip("Optional isolated peer fixture export")
    fixtures = []
    for selected in (destination("whatsapp", "+33612345678", None), destination()):
        if selected["channel"] == "email":
            booking["result"]["phone"] = ""
        row = make_row(owner, provider, selected)
        with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
            fixtures.append({"channel": selected["channel"], "source": source.document(row)})
    Path(output).write_text(json.dumps(fixtures, ensure_ascii=False, indent=2), encoding="utf-8")


def test_preview_network_failure_stays_read_only(owner, provider):
    import httpx

    from apps.notifications.manual_guest_email import verify_preview

    row = ready(make_row(owner, provider, destination()))
    with patch(
        "apps.notifications.manual_guest_transport.call", side_effect=httpx.ReadTimeout("test")
    ):
        with pytest.raises(ValidationError):
            verify_preview(row)
    row.refresh_from_db()
    assert row.status == "ready" and not row.confirmed_at
    assert not EmailDelivery.objects.exists()


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_real_linked_booking_intent_language_without_hostaway_locale(
    client, owner, provider, booking, language
):
    from datetime import UTC, datetime

    from apps.notifications.manual_current_stays import current_stays
    from apps.properties.models import Property
    from apps.reservations.services.hostaway_booking import prepare_local_reservation
    from tests.test_hostaway_booking_phase5 import make_intent

    prop = Property.objects.get(hostaway_listing_map_id=8001)
    intent = make_intent(property_obj=prop, listing_map_id=8001)
    intent.language = language
    intent.save(update_fields=["language"])
    reservation = prepare_local_reservation(intent)
    reservation.hostaway_reservation_id = booking["result"]["id"]
    reservation.save(update_fields=["hostaway_reservation_id"])
    booking["result"]["guestLocale"] = None
    provider.guest_stay_page.return_value = [booking["result"]]
    expected_label = {"ar": "العربية", "en": "الإنجليزية", "fr": "الفرنسية"}[language]
    snapshot = source.booking_snapshot(88001234, client=provider, details=True)
    assert snapshot["language"] == language
    assert snapshot["guest_language_label"] == expected_label
    current = current_stays(provider, now=datetime(2026, 12, 16, 4, tzinfo=UTC))
    assert current["bookings"][0]["guest_language"] == expected_label
    client.force_login(owner)
    with (
        patch("apps.notifications.manual_guest_views.HostawayClient") as hostaway,
        patch(
            "apps.notifications.manual_current_stays.timezone.now",
            return_value=datetime(2026, 12, 16, 4, tzinfo=UTC),
        ),
    ):
        hostaway.return_value.__enter__.return_value = provider
        response = client.get(reverse("notifications:guest_messages"))
        compose = client.get(reverse("notifications:guest_message_compose", args=[88001234]))
    assert response.status_code == compose.status_code == 200
    assert compose.context["form"].initial["language"] == language
