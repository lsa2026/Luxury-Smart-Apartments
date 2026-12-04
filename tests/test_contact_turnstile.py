from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
import pytest
from django.core.cache import cache
from django.test import Client

from apps.core import contact_challenge
from apps.core.models import ContactMessage, SitePage
from apps.notifications.models import EmailDelivery
from tests.test_public_copy_contact_phone import data

pytestmark = pytest.mark.django_db
GOOD = {"success": True, "hostname": "luxurysmartapartments.com", "action": "contact"}


@pytest.fixture(autouse=True)
def enabled(settings):
    cache.clear()
    settings.CONTACT_TURNSTILE_ENABLED = True
    settings.CONTACT_TURNSTILE_SITE_KEY = "unit-site-key"
    settings.CONTACT_TURNSTILE_SECRET_KEY = "unit-secret-key"
    settings.CONTACT_NOTIFICATION_EMAIL_ENABLED = False
    settings.ADMIN_NOTIFICATION_EMAIL_ENABLED = True
    settings.OPERATIONS_EMAIL = "operations@example.invalid"
    settings.EMAIL_DELIVERY_ENABLED = False
    yield
    cache.clear()


def submit(token="verified-token", *, client=None, language="ar"):
    return (client or Client()).post(
        f"/{language}/contact/", {**data(), "cf-turnstile-response": token}
    )


def test_verified_contact_is_saved_with_admin_notice_but_no_confirmation(
    django_capture_on_commit_callbacks,
):
    with (
        patch.object(
            contact_challenge.httpx, "post", return_value=httpx.Response(200, json=GOOD)
        ) as api,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = submit()
    assert response.status_code == 302
    assert ContactMessage.objects.count() == 1
    assert list(EmailDelivery.objects.values_list("message_type", flat=True)) == [
        "contact_admin_alert"
    ]
    assert api.call_args.args == (contact_challenge.VERIFY_URL,)
    assert api.call_args.kwargs["data"] == {
        "secret": "unit-secret-key",
        "response": "verified-token",
    }
    assert api.call_args.kwargs["follow_redirects"] is False


@pytest.mark.parametrize("token", ["", "   ", "x" * 2049])
def test_missing_or_oversized_token_cannot_save_or_notify(token):
    with patch.object(contact_challenge.httpx, "post") as api:
        response = submit(token)
    assert response.status_code == 400
    api.assert_not_called()
    assert ContactMessage.objects.count() == EmailDelivery.objects.count() == 0
    assert data()["subject"] in response.content.decode()


@pytest.mark.parametrize(
    "result",
    [
        {**GOOD, "success": False},
        {**GOOD, "success": "true"},
        {**GOOD, "hostname": "attacker.example"},
        {**GOOD, "action": "other_form"},
        {"success": True},
        [GOOD],
    ],
)
def test_invalid_verification_cannot_save_or_notify(result):
    with patch.object(
        contact_challenge.httpx, "post", return_value=httpx.Response(200, json=result)
    ):
        response = submit()
    assert response.status_code == 400
    assert ContactMessage.objects.count() == EmailDelivery.objects.count() == 0


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500), httpx.Response(302), httpx.Response(200, text="not JSON")],
)
def test_provider_error_fails_closed_and_keeps_form_values(response):
    with patch.object(contact_challenge.httpx, "post", return_value=response):
        result = submit()
    assert result.status_code == 503
    assert ContactMessage.objects.count() == EmailDelivery.objects.count() == 0
    assert data()["message"] in result.content.decode()


def test_provider_timeout_fails_closed():
    with patch.object(contact_challenge.httpx, "post", side_effect=httpx.ReadTimeout("timeout")):
        assert submit().status_code == 503
    assert ContactMessage.objects.count() == EmailDelivery.objects.count() == 0


def test_verified_token_cannot_be_replayed_from_a_different_session():
    with patch.object(contact_challenge.httpx, "post", return_value=httpx.Response(200, json=GOOD)):
        assert submit(client=Client()).status_code == 302
        assert submit(client=Client()).status_code == 400
    assert ContactMessage.objects.count() == 1


def test_concurrent_successful_provider_responses_allow_only_one_token_use():
    with patch.object(contact_challenge.httpx, "post", return_value=httpx.Response(200, json=GOOD)):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(contact_challenge.verify, ["same-token"] * 8))
    assert results.count(None) == 1
    assert results.count("invalid") == 7


def test_cache_failure_never_grants_acceptance():
    with (
        patch.object(contact_challenge.httpx, "post", return_value=httpx.Response(200, json=GOOD)),
        patch.object(contact_challenge.cache, "add", side_effect=ConnectionError),
    ):
        assert contact_challenge.verify("token") == "unavailable"


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_widget_and_policy_are_contact_only_and_compact_for_mobile(language):
    response = Client().get(f"/{language}/contact/")
    html = response.content.decode()
    assert response.status_code == 200
    assert 'data-sitekey="unit-site-key"' in html
    assert 'data-action="contact"' in html
    assert 'data-size="compact"' in html
    assert 'data-language="' + language + '"' in html
    assert "unit-secret-key" not in html
    assert "https://challenges.cloudflare.com" in response["Content-Security-Policy"]
    other = Client().get(f"/{language}/about/")
    assert "https://challenges.cloudflare.com" not in other["Content-Security-Policy"]


@pytest.mark.parametrize("site_key", ["", "1x00000000000000000000AA"])
def test_missing_or_testing_configuration_cannot_enable_public_acceptance(settings, site_key):
    settings.CONTACT_TURNSTILE_SITE_KEY = site_key
    with patch.object(contact_challenge.httpx, "post") as api:
        assert submit().status_code == 503
    api.assert_not_called()
    html = Client().get("/ar/contact/").content.decode()
    assert 'type="submit" disabled' in html
    assert ContactMessage.objects.count() == EmailDelivery.objects.count() == 0


def test_original_honeypot_still_rejects_before_verification():
    with patch.object(contact_challenge.httpx, "post") as api:
        assert Client().post("/ar/contact/", {**data(), "website": "spam"}).status_code == 400
    api.assert_not_called()
    assert ContactMessage.objects.count() == 0


def test_unpublished_contact_still_rejects_before_verification():
    SitePage.objects.filter(slug="contact").update(is_published=False)
    with patch.object(contact_challenge.httpx, "post") as api:
        assert submit().status_code == 404
    api.assert_not_called()
    assert ContactMessage.objects.count() == 0


def test_disabled_feature_keeps_existing_submission_path(settings):
    settings.CONTACT_TURNSTILE_ENABLED = False
    with patch.object(contact_challenge.httpx, "post") as api:
        assert submit("").status_code == 302
    api.assert_not_called()
