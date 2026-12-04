import json
from datetime import UTC, datetime, timedelta

import pytest
from django.test import RequestFactory

from apps.notifications import direct_message_auth as auth

KEY = "a" * 64  # synthetic only


@auth.authenticated()
def source_view(request):
    return auth.response("authenticated_not_send_authority", 200)


def request(**options):
    return RequestFactory().post(
        "/existing-source/",
        data="{}",
        content_type="application/json",
        secure=True,
        HTTP_AUTHORIZATION="Bearer " + KEY,
        **options,
    )


def test_missing_configuration_is_closed(settings):
    settings.N8N_WEBSITE_MESSAGE_KEY = ""
    assert source_view(request()).status_code == 503
    assert auth.enabled() is False


def test_dedicated_key_authenticates_without_enabling_producer(settings):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    value = source_view(request())
    assert value.status_code == 200 and auth.enabled() is False
    assert json.loads(value.content)["code"] == "authenticated_not_send_authority"
    assert value["Cache-Control"].startswith("private, no-store")


@pytest.mark.parametrize("key", ["Bearer " + "b" * 64, "Bearer SAMA", "", "Basic opaque"])
def test_other_credentials_are_not_accepted(settings, key):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    value = request()
    value.META["HTTP_AUTHORIZATION"] = key
    assert source_view(value).status_code == 401


def test_insecure_query_and_wrong_content_type_rejected(settings):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    value = request()
    value.META["wsgi.url_scheme"] = "http"
    assert source_view(value).status_code == 403
    value = request()
    value.GET = {"token": "not_allowed"}
    assert source_view(value).status_code == 400
    value = RequestFactory().post(
        "/existing-source/",
        data="{}",
        content_type="text/plain",
        secure=True,
        HTTP_AUTHORIZATION="Bearer " + KEY,
    )
    assert source_view(value).status_code == 400


def test_size_and_method_are_bounded(settings):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    value = RequestFactory().post(
        "/existing-source/",
        data="x" * 65537,
        content_type="application/json",
        secure=True,
        HTTP_AUTHORIZATION="Bearer " + KEY,
    )
    assert source_view(value).status_code == 400
    value = RequestFactory().get(
        "/existing-source/", secure=True, HTTP_AUTHORIZATION="Bearer " + KEY
    )
    assert source_view(value).status_code == 405


@pytest.mark.parametrize("delta,expected", [(-1, False), (0, True), (1, True)])
def test_shared_future_rollout_barrier_has_exact_boundary(settings, monkeypatch, delta, expected):
    at = datetime(2026, 12, 4, 12, tzinfo=UTC)
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = at.isoformat()
    monkeypatch.setattr(auth.timezone, "now", lambda: at + timedelta(microseconds=delta))
    assert auth.enabled() is expected
    # Historical callbacks authenticate even before the new admission barrier.
    assert source_view(request()).status_code == 200


@pytest.mark.parametrize("value", ["invalid", "2026-12-04T12:00:00", None])
def test_malformed_or_naive_rollout_barrier_fails_closed(settings, value):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = value
    assert auth.enabled() is False


@pytest.mark.parametrize("delta,retired", [(-1, False), (0, True), (1, True)])
def test_old_transport_does_not_resume_when_new_producer_paused(
    settings, monkeypatch, delta, retired
):
    at = datetime(2026, 12, 4, 12, tzinfo=UTC)
    settings.N8N_WEBSITE_MESSAGE_KEY = ""
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = at.isoformat()
    monkeypatch.setattr(auth.timezone, "now", lambda: at + timedelta(microseconds=delta))
    assert auth.enabled() is False
    assert auth.legacy_retired() is retired


def test_retired_legacy_receipt_fetch_never_opens_root_connection(settings, monkeypatch):
    from apps.reservations import message_receipts

    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = "2026-12-04T00:00:00Z"
    monkeypatch.setattr(auth.timezone, "now", lambda: datetime(2026, 12, 4, 12, tzinfo=UTC))
    with pytest.raises(ValueError, match="legacy_transport_retired"):
        message_receipts.fetch("synthetic-old-rid", "synthetic-not-a-capability")
