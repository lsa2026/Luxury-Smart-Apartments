import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from apps.notifications import manual_guest_source as source
from apps.notifications.direct_message_codec import sha
from apps.reservations.access_guide_pdf_v2 import FIELDS
from tests import test_manual_guest_messages as fixtures

manual_settings, owner, booking, provider = (
    fixtures.manual_settings,
    fixtures.owner,
    fixtures.booking,
    fixtures.provider,
)
pytestmark = pytest.mark.django_db(transaction=True)
KEY = "c" * 64


def property_snapshot(language):
    return {
        "contract_version": "yc20-manual-property-resolve-1",
        "state": "ready",
        "listing_map_id": 8001,
        "language": language,
        "source_ref": "canonical:public.apartments_info",
        "source_evidence_ref": "yc20-manual-property-resolve-1:" + "a" * 64,
        "google_review": None,
        "property": {
            "listing_map_id": 8001,
            "address_ar": "عنوان تجريبي",
            "address_en": "Synthetic property address",
            "address_fr": "Adresse de test",
            "wifi_net": "SYNTHETIC-WIFI",
            "wifi_pass": "synthetic-not-real",
            "map_url": "https://example.invalid/map",
            "video_url": "https://example.invalid/video",
            "gate_code": "SYNTHETIC-GATE",
            "timezone": "Asia/Riyadh",
        },
    }


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
@pytest.mark.parametrize("video_url", ["https://example.invalid/video", ""])
def test_actual_tcp_current_then_private_pdf_no_root(
    live_server, owner, provider, settings, language, video_url
):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    settings.ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED = False
    settings.SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
        row = source.create(
            SimpleNamespace(user=owner), 88001234, language, "checkin_guide", client=provider
        )
        path = live_server.url + "/reservations/sama/admin-guest-message/"
        headers = {"Authorization": "Bearer " + KEY, "X-Forwarded-Proto": "https"}
        current = httpx.post(
            path,
            headers=headers,
            json={
                "contract_version": "site01-direct-source-1",
                "source": "guest_manual",
                "business_id": str(row.pk),
                "read_mode": "current",
            },
            timeout=10,
        )
        assert current.status_code == 200, current.text[:120]
        snapshot = current.json()
        values = dict(snapshot["context"]["values"])
        prop = property_snapshot(language)["property"]
        values.update(
            {
                key: prop[key]
                for key in (
                    "wifi_net",
                    "wifi_pass",
                    "map_url",
                    "video_url",
                    "gate_code",
                    "timezone",
                )
            }
        )
        values["property_address"] = prop["address_" + language]
        values = {key: values[key] for key in FIELDS}
        values["video_url"] = video_url
        body = {
            "contract_version": "site01-direct-pdf-render-1",
            "language": language,
            "values": values,
            "values_sha256": sha(values),
        }
        with patch(
            "apps.notifications.direct_message_current.current",
            side_effect=AssertionError("No current/Root read in pure render"),
        ):
            pdf = httpx.post(path, headers=headers, json=body, timeout=10)
        assert pdf.status_code == 200, pdf.text[:120]
        attachment = pdf.json()
        assert set(attachment) == {"media_type", "filename", "sha256", "data_base64"}
        raw = base64.b64decode(attachment["data_base64"], validate=True)
        assert raw.startswith(b"%PDF-") and hashlib.sha256(raw).hexdigest() == attachment["sha256"]
        assert attachment["filename"] == f"arrival-guide-{language}.pdf"
        row.refresh_from_db()
        assert row.status == "draft" and row.confirmed_at is None and row.preview == {}
        bad = dict(body, values_sha256="b" * 64)
        assert httpx.post(path, headers=headers, json=bad).status_code == 409
        missing = {key: value for key, value in values.items() if key != "video_url"}
        bad = dict(body, values=missing, values_sha256=sha(missing))
        assert httpx.post(path, headers=headers, json=bad).status_code == 409
        bad = dict(body, values={"guest_name": "untrusted caller"})
        assert httpx.post(path, headers=headers, json=bad).status_code == 409
        bad = dict(body, arbitrary_pdf="caller-data")
        assert httpx.post(path, headers=headers, json=bad).status_code == 409
