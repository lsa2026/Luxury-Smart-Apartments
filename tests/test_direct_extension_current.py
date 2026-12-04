import json
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import Client

from apps.notifications.direct_message_ownership import mark_new_relay
from tests import test_extension_checkout_source_v2 as fixtures
from tests.direct_peer_export import export

due = fixtures.due
active = fixtures.active
setup_extension = fixtures.setup_extension
pytestmark = pytest.mark.django_db


def test_actual_extension_current_has_complete_renderer_context(due, settings):
    _, row = due
    settings.N8N_WEBSITE_MESSAGE_KEY = "a" * 64
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    with transaction.atomic():
        mark_new_relay(row, "extension_checkout", created=True)
    settings.MESSAGE_SOURCE_AUTH_ENABLED = False
    settings.MESSAGE_RECEIPTS_ENABLED = False
    with patch("apps.reservations.message_receipts.fetch", side_effect=AssertionError("Root")):
        response = Client().post(
            "/integrations/stay-extensions/checkout/source-authorization/",
            data=json.dumps(
                {
                    "contract_version": "site01-direct-source-1",
                    "source": "extension_checkout",
                    "business_id": str(row.pk),
                    "read_mode": "current",
                }
            ),
            content_type="application/json",
            secure=True,
            HTTP_AUTHORIZATION="Bearer " + "a" * 64,
        )
    assert response.status_code == 200, response.content
    value = response.json()
    assert value["state"] == "ready", value
    assert value["source_locator"]["family"] == "lsa_ext_checkout"
    assert value["context"]["source_context_ref"]
    assert value["context"]["recipient_binding_sha256"]
    assert value["facts"]["source_family"] == value["context"]["source_family"]
    export("extension-checkout", value)
