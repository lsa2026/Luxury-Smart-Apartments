import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from django.core import mail
from django.core.exceptions import ValidationError
from django.test import Client

from apps.notifications import direct_message_client as carrier
from apps.notifications import manual_guest_source as source
from apps.notifications import manual_guest_transport as transport
from apps.notifications.models import EmailDelivery
from apps.reservations.website_template_selector_v2 import content_digest2, digest2, manifests
from tests import test_manual_guest_messages as original
from tests.direct_peer_export import export
from tests.test_direct_message_result import snapshot

manual_settings = original.manual_settings
owner = original.owner
booking = original.booking
provider = original.provider
pytestmark = pytest.mark.django_db
KEY = "b" * 64


@pytest.fixture
def direct_settings(settings):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.EMAIL_DELIVERY_ENABLED = True


def preview(row):
    packet = source.packet(row)
    bindings, pins = manifests()
    binding = next(
        b
        for b in bindings["templates"]
        if b["name"] == packet["template_ref"] and b["language"] == row.language
    )
    pin = next(
        p
        for p in pins["snapshots"]
        if p["name"] == binding["name"] and p["language"] == row.language
    )
    message = {
        "mode": "template",
        "template_ref": binding["name"],
        "variables": [packet["values"][key] for key in binding["ordered_source_keys"]],
        "components_sha256": pin["components_sha256"],
        "attachment": None,
    }
    value = {
        "contract_version": carrier.PREVIEW,
        "request_id": str(row.pk),
        "delivery_id": str(row.pk),
        "source_fingerprint": packet["source_fingerprint"],
        "property_evidence_ref": "synthetic-property:" + "a" * 64,
        "language": row.language,
        "message": message,
        "content_digest": content_digest2(row.language, message),
        "body": transport._preview_body(message, row.language),
        "media": None,
        "selection_ref": "synthetic-js-pin:" + "a" * 64,
        "wire_format_version": transport.WIRE,
    }
    value["preview_ref"] = digest2(
        [
            carrier.PREVIEW,
            {k: v for k, v in packet.items() if k != "preview_ref"},
            source.authorization(row, current=False, direct=True),
            value["property_evidence_ref"],
            row.language,
            message,
            value["body"],
            None,
            value["selection_ref"],
            transport.WIRE,
        ]
    )
    return {"preview": value, "attachment": None}


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_manual_preview_current_and_result_on_existing_endpoints(
    owner, provider, direct_settings, settings, language
):
    with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
        row = source.create(
            SimpleNamespace(user=owner), 88001234, language, "house_rules", client=provider
        )
        from apps.notifications.direct_message_current import current

        export("manual-" + language, current("guest_manual", str(row.pk)))
        settings.ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED = False
        with patch.object(carrier, "call", side_effect=lambda *a, **kw: preview(row)) as outbound:
            row = transport.prepare(row.pk)
        assert outbound.call_args.args == ("guest_manual", row.pk, "preview")
        response = Client().post(
            "/reservations/sama/admin-guest-message/",
            data=json.dumps(
                {
                    "contract_version": "site01-direct-source-1",
                    "read_mode": "current",
                    "source": "guest_manual",
                    "business_id": str(row.pk),
                }
            ),
            content_type="application/json",
            secure=True,
            HTTP_AUTHORIZATION="Bearer " + KEY,
        )
        assert response.status_code == 200, response.content
        assert response.json()["facts"]["action_state"] == "preview"
        assert response.json()["facts"]["reviewed_preview"] is None
        assert len(response.json()) == 13
        with patch("apps.notifications.tasks.send_manual_guest_message_task.delay"):
            transport.confirm(row.pk, SimpleNamespace(user=owner))
        confirmed = current("guest_manual", str(row.pk))
        assert confirmed["facts"]["reviewed_preview"] == row.preview
        assert len(confirmed["facts"]["reviewed_preview"]) == 13
        with patch.object(transport.httpx, "Client", side_effect=AssertionError("Root called")):
            with pytest.raises(ValidationError, match="Root receipts"):
                transport.import_receipt(row.pk, "a" * 64)
        admitted = snapshot(business_id=str(row.pk), content_sha256=row.preview["content_digest"])
        with patch.object(carrier, "call", return_value=admitted):
            assert transport.deliver(row.pk) == "accepted"
        row.refresh_from_db()
        assert row.status == "accepted" and row.receipt["send_success"] is False
        assert row.receipt["direct_transport"]["result"]["total_attempts"] == 1
        with patch.object(carrier, "call") as outbound:
            assert transport.deliver(row.pk) == "accepted"
            outbound.assert_not_called()
        assert (
            source.booking_snapshot(88001234, client=provider)["recipient_e164"] == "+16462817246"
        )


def test_email_render_only_then_existing_branded_smtp_once(owner, provider, direct_settings):
    destination = {
        "version": 1,
        "channel": "email",
        "phone": None,
        "email": "relative@example.invalid",
    }
    with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
        row = source.create(
            SimpleNamespace(user=owner),
            88001234,
            "en",
            "house_rules",
            client=provider,
            destination=destination,
        )
        from apps.notifications.direct_message_current import current

        export("manual-email", current("guest_manual", str(row.pk)))
        with patch.object(carrier, "call", side_effect=lambda *a, **kw: preview(row)) as outbound:
            transport.prepare(row.pk)
            with patch("apps.notifications.tasks.send_manual_guest_message_task.delay"):
                transport.confirm(row.pk, SimpleNamespace(user=owner))
            assert transport.deliver(row.pk) == "accepted"
        assert all(call.args[2] == "preview" for call in outbound.call_args_list)
        assert len(mail.outbox) == 1 and mail.outbox[0].to == [destination["email"]]
        assert mail.outbox[0].alternatives and "Luxury" in mail.outbox[0].subject
        row.refresh_from_db()
        assert row.receipt["direct_transport"]["owner"] == "n8n_ycloud"
        assert EmailDelivery.objects.get(recipient_reference=str(row.pk)).attempt_count == 1
        assert transport.deliver(row.pk) == "accepted" and len(mail.outbox) == 1


def test_timeout_is_unknown_and_retry_does_not_fallback_or_resubmit(
    owner, provider, direct_settings
):
    with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
        row = source.create(
            SimpleNamespace(user=owner), 88001234, "ar", "house_rules", client=provider
        )
        with patch.object(carrier, "call", side_effect=lambda *a, **kw: preview(row)):
            transport.prepare(row.pk)
        with patch("apps.notifications.tasks.send_manual_guest_message_task.delay"):
            transport.confirm(row.pk, SimpleNamespace(user=owner))
        with patch.object(carrier, "call", side_effect=TimeoutError) as outbound:
            assert transport.deliver(row.pk) == "unknown"
            assert transport.deliver(row.pk) == "unknown"
            assert outbound.call_count == 1


def test_invalid_owned_metadata_never_falls_back_to_root(owner, provider, direct_settings):
    row = source.create(SimpleNamespace(user=owner), 88001234, "ar", "house_rules", client=provider)
    row.receipt["direct_transport"]["owner"] = "unverified"
    row.save(update_fields=["receipt"])
    assert not source.available(row)
    with patch.object(transport.httpx, "Client", side_effect=AssertionError("Root called")):
        with pytest.raises(ValueError, match="owner_unverified"):
            transport.call(row, "preview")
    with pytest.raises(ValidationError, match="disabled"):
        source.authorization(row, current=False)


@pytest.mark.parametrize(
    "error",
    [
        ValueError("direct_transport_unavailable"),
        httpx.ReadTimeout("timeout"),
        KeyError("business_id"),
    ],
)
def test_refresh_transport_failure_is_visible_without_mutation_or_resubmit(
    client, owner, provider, direct_settings, error
):
    with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
        row = source.create(
            SimpleNamespace(user=owner), 88001234, "ar", "house_rules", client=provider
        )
        with patch.object(carrier, "call", side_effect=lambda *a, **kw: preview(row)):
            transport.prepare(row.pk)
        with patch("apps.notifications.tasks.send_manual_guest_message_task.delay"):
            transport.confirm(row.pk, SimpleNamespace(user=owner))
        with patch.object(carrier, "call", side_effect=TimeoutError):
            assert transport.deliver(row.pk) == "unknown"
    row.refresh_from_db()
    receipt_before = row.receipt
    client.force_login(owner)
    with (
        patch.object(carrier, "call", side_effect=error) as outbound,
        patch("apps.notifications.tasks.send_manual_guest_message_task.delay") as submit,
    ):
        response = client.post(f"/admin/operations/guest-messages/{row.pk}/", {"action": "refresh"})
    assert response.status_code == 302
    assert "تعذّر التحقق من حالة الإرسال" in str(list(response.wsgi_request._messages)[0])
    outbound.assert_called_once_with("guest_manual", row.pk, "status")
    submit.assert_not_called()
    row.refresh_from_db()
    assert row.status == "unknown" and row.error_code == "direct_submit_unverified"
    assert row.receipt == receipt_before
