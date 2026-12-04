import json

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
