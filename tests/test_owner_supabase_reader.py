import base64
import json
from datetime import UTC, datetime
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialLogin
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from django.urls import reverse

from apps.accounts.access import OWNER_GOOGLE_SESSION_KEY
from apps.accounts.models import OperationsManager
from apps.core import owner_supabase_reader as reader
from apps.core.owner_supabase_views import OWNER_EMAIL

pytestmark = pytest.mark.django_db
_DUMMY_PASSWORD = "synthetic-reader-password"
TEST_REMINDERS = reader.ReaderRelation(
    key="s02-reminders",
    project="messages",
    label="تذكيرات تجريبية",
    schema="test_projections",
    name="sample_reminders",
    source=reader.ReaderSource(host="reader.example.test", principal="demo_reader.fixture"),
    columns=(
        reader.ReaderColumn("reminder_kind", "choice", True, True, ("checkin", "checkout")),
        reader.ReaderColumn("state", "choice", True, True, ("waiting", "complete")),
        reader.ReaderColumn("due_at", "timestamp", sortable=True),
        reader.ReaderColumn("updated_at", "timestamp", sortable=True),
    ),
    default_order=(
        ("due_at", "desc"),
        ("updated_at", "desc"),
        ("reminder_kind", "asc"),
        ("state", "asc"),
    ),
)
TEST_CATALOG = [
    [
        "messages",
        "مشروع اختباري",
        True,
        [
            ["s02-reminders", "test_projections", "sample_reminders", "v"],
            ["public--sample_private", "public", "sample_private", "r"],
        ],
    ],
    ["gold", "مشروع متوقف", False, []],
]


@pytest.fixture(autouse=True)
def enabled_reader():
    with (
        override_settings(
            OPERATIONS_OWNER_ENFORCEMENT_ENABLED=True,
            OPERATIONS_OWNER_EMAIL=OWNER_EMAIL,
            GOOGLE_SIGN_IN_ENABLED=True,
            SOCIALACCOUNT_LOGIN_ON_GET=True,
            OWNER_SUPABASE_READER_ENABLED=True,
            OWNER_SUPABASE_READER_CATALOG=base64.urlsafe_b64encode(
                json.dumps(TEST_CATALOG).encode()
            ).decode(),
            OWNER_SUPABASE_READER_PASSWORD=_DUMMY_PASSWORD,
        ),
        patch.object(reader, "LIVE_ROWS_APPROVED", True),
        patch.object(reader, "REVIEWED_RELATIONS", (TEST_REMINDERS,)),
    ):
        yield


def google_callback(email=OWNER_EMAIL, *, verified=True, subject="synthetic-owner-google-id"):
    app = SocialApp.objects.create(
        provider="google", name="Test", client_id="test-client", secret="test-secret"
    )
    client = Client()
    start = client.get(
        "/accounts/google/login/", {"process": "login", "next": reverse("owner_supabase_reader")}
    )
    oauth_state = parse_qs(urlsplit(start.url).query)["state"][0]
    social = SocialLogin(
        provider=GoogleProvider(request=None, app=app),
        user=get_user_model()(email=email),
        account=SocialAccount(
            provider="google",
            uid=subject,
            extra_data={"email": email, "email_verified": verified},
        ),
        email_addresses=[EmailAddress(email=email, verified=verified, primary=True)],
    )
    with (
        patch(
            "allauth.socialaccount.providers.oauth2.client.OAuth2Client.get_access_token",
            return_value={"access_token": "synthetic-only", "token_type": "Bearer"},
        ),
        patch(
            "allauth.socialaccount.providers.google.views.GoogleOAuth2Adapter.complete_login",
            return_value=social,
        ),
    ):
        client.get("/accounts/google/login/callback/", {"code": "synthetic", "state": oauth_state})
    return client


def reminder_url():
    return reverse("owner_supabase_relation", args=[TEST_REMINDERS.project, TEST_REMINDERS.key])


@pytest.mark.parametrize("full", [False, True])
def test_google_manager_cannot_read_catalog_or_rows(full):
    manager_email = "synthetic-manager@example.test"
    OperationsManager.objects.create(email=manager_email, full_operations=full)
    manager = google_callback(manager_email, subject="synthetic-manager-google-id")
    assert manager.get(reverse("notifications:hub")).status_code == 200
    assert (
        reverse("owner_supabase_reader")
        not in manager.get(reverse("notifications:hub")).content.decode()
    )
    with patch.object(reader, "catalog") as catalog, patch.object(reader, "read_page") as read:
        for path in (reverse("owner_supabase_reader"), reminder_url()):
            assert manager.get(path).status_code == 403
        catalog.assert_not_called()
        read.assert_not_called()


@pytest.mark.parametrize("account", ["anonymous", "guest", "staff", "other_superuser", "password"])
def test_denied_before_catalog_or_provider(account):
    client = Client()
    if account != "anonymous":
        email = OWNER_EMAIL if account == "password" else "other@example.test"
        user = get_user_model().objects.create_user(
            username=email,
            email=email,
            is_staff=account in {"staff", "other_superuser", "password"},
            is_superuser=account in {"other_superuser", "password"},
        )
        client.force_login(user)
    # The independent exact-email fence still applies if the general control is off.
    with (
        override_settings(OPERATIONS_OWNER_ENFORCEMENT_ENABLED=False),
        patch.object(reader, "catalog") as catalog,
        patch.object(reader, "read_page") as read,
    ):
        for path in (reverse("owner_supabase_reader"), reminder_url()):
            response = client.get(path)
            assert response.status_code == (302 if account == "anonymous" else 403)
            assert b"test_projections" not in response.content
        catalog.assert_not_called()
        read.assert_not_called()


def test_complete_google_callback_reaches_catalog_and_relogin_clears_proof():
    client = google_callback()
    proof = client.session[OWNER_GOOGLE_SESSION_KEY]
    assert proof["email"] == OWNER_EMAIL
    assert proof["subject"] == "synthetic-owner-google-id"

    catalog = client.get(reverse("owner_supabase_reader"))
    assert catalog.status_code == 200
    assert "no-store" in catalog["Cache-Control"] and "private" in catalog["Cache-Control"]
    assert catalog["X-Robots-Tag"] == "noindex, nofollow, noarchive"
    assert catalog["Referrer-Policy"] == "no-referrer"
    assert reminder_url() in catalog.content.decode()

    user = get_user_model().objects.get(email=OWNER_EMAIL)
    client.force_login(user)
    assert OWNER_GOOGLE_SESSION_KEY not in client.session
    assert client.get(reminder_url()).status_code == 403


def test_unverified_google_or_revoked_subject_cannot_read():
    verified = google_callback()
    SocialAccount.objects.filter(provider="google").delete()
    with patch.object(reader, "read_page") as read:
        assert verified.get(reminder_url()).status_code == 403
        # Google supplied the owner address but did not verify it.
        SocialApp.objects.all().delete()
        unverified = google_callback(verified=False, subject="wrong-proof")
        assert OWNER_GOOGLE_SESSION_KEY not in unverified.session
        assert unverified.get(reminder_url()).status_code in (302, 403)
        read.assert_not_called()


def test_only_the_reviewed_relation_can_query_and_all_values_are_checked():
    client = google_callback()
    raw = reverse("owner_supabase_relation", args=["messages", "public--sample_private"])
    disabled = reverse("owner_supabase_reader") + "?project=gold"
    with patch.object(reader, "read_page") as read:
        for bad in (
            {"sql": "select 1"},
            {"order": "guest_phone"},
            {"q": "not-approved"},
            {"page": 41},
            {"direction": "another"},
        ):
            assert client.get(reminder_url(), bad).status_code == 400
        for method in ("post", "put", "patch", "delete"):
            assert getattr(client, method)(reminder_url()).status_code == 405
        assert client.get(raw).status_code == 200
        assert "العرض مقيّد" in client.get(raw).content.decode()
        assert client.get(disabled).status_code == 200
        assert client.get("/admin/operations/supabase/messages/not-reviewed/").status_code == 404
        assert client.head(reminder_url()).status_code == 200
        read.assert_not_called()

        read.return_value = reader.ReaderPage(
            (("checkout", "waiting", "2027-01-02T11:00:00+00:00", "2027-01-01T10:00:00+00:00"),),
            True,
        )
        response = client.get(
            reminder_url(), {"q": "checkout", "order": "state", "direction": "desc", "page": 2}
        )
        assert response.status_code == 200
        html = response.content.decode()
        assert _DUMMY_PASSWORD not in html
        assert "guest_phone" not in html and "2027-01-02T11:00" in html
        read.assert_called_once_with(
            TEST_REMINDERS, query="checkout", sort="state", descending=True, page=2
        )


def test_query_is_bounded_and_cannot_be_redirected_to_raw_tables():
    statement, params = reader._row_statement(TEST_REMINDERS, "checkout", "state", True, 2)
    assert statement.as_string() == (
        'SELECT "reminder_kind", "state", "due_at", "updated_at" '
        'FROM "test_projections"."sample_reminders" WHERE "reminder_kind" = %s '
        'ORDER BY "state" DESC, "due_at" DESC, "updated_at" DESC, "reminder_kind" ASC '
        "LIMIT %s OFFSET %s"
    )
    assert params == ("checkout", 26, 25)
    with pytest.raises(reader.ReaderUnavailable):
        reader._row_statement(TEST_REMINDERS, "unknown", "email", False, 1)


def test_transport_verifies_role_and_tls_then_displays_only_valid_values():
    now = datetime(2027, 1, 1, tzinfo=UTC)
    cursor = Mock()
    cursor.fetchone.return_value = ("demo_reader", "demo_reader", "on")
    cursor.fetchmany.return_value = [("checkout", "waiting", now, now)] * 26
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    cursor_context = Mock()
    cursor_context.__enter__ = Mock(return_value=cursor)
    cursor_context.__exit__ = Mock(return_value=False)
    connection.cursor.return_value = cursor_context

    with patch.object(psycopg, "connect", return_value=connection) as connect:
        response = reader.read_page(TEST_REMINDERS, query="", sort="", descending=False, page=1)
        assert len(response.rows) == 25 and response.has_next
        assert response.rows[0] == (
            "checkout",
            "waiting",
            "2027-01-01T00:00:00+00:00",
            "2027-01-01T00:00:00+00:00",
        )
        assert connect.call_args.kwargs["sslmode"] == "verify-full"
        assert connect.call_args.kwargs["user"] == TEST_REMINDERS.source.principal
        assert connection.read_only is True
        assert cursor.execute.call_args_list[0].args[0] == "SET LOCAL statement_timeout = '2000ms'"

        cursor.fetchmany.return_value = [("checkout", "do-not-expose-this-value", now, now)]
        with pytest.raises(reader.ReaderUnavailable):
            reader.read_page(TEST_REMINDERS, query="", sort="", descending=False, page=1)

        cursor.execute.reset_mock()
        cursor.fetchone.return_value = ("postgres", "postgres", "off")
        with pytest.raises(reader.ReaderUnavailable):
            reader.read_page(TEST_REMINDERS, query="", sort="", descending=False, page=1)
        assert cursor.execute.call_count == 2


def test_source_failures_and_disabled_route_do_not_expose_data():
    client = google_callback()
    with patch.object(psycopg, "connect", side_effect=psycopg.Error("private diagnostic")):
        response = client.get(reminder_url())
        assert response.status_code == 503
        assert b"private diagnostic" not in response.content
        assert _DUMMY_PASSWORD.encode() not in response.content
    with override_settings(OWNER_SUPABASE_READER_ENABLED=False):
        assert client.get(reminder_url()).status_code == 404
        assert (
            reverse("owner_supabase_reader")
            not in client.get(reverse("notifications:hub")).content.decode()
        )


def test_catalog_remains_available_with_live_rows_disabled():
    client = google_callback()
    with (
        patch.object(reader, "LIVE_ROWS_APPROVED", False),
        patch.object(psycopg, "connect") as connect,
    ):
        assert client.get(reverse("owner_supabase_reader")).status_code == 200
        detail = client.get(reminder_url())
        assert detail.status_code == 200
        assert "البيانات الحية غير متاحة" in detail.content.decode()
        assert "reminder_kind" not in detail.content.decode()
        connect.assert_not_called()


def test_restricted_catalog_accepts_names_only_and_fails_closed_on_bad_payload():
    client = google_callback()
    invalid = [["messages", "fixture", True, [["raw", "demo", "raw", "r", ["private_column"]]]]]
    encoded = base64.urlsafe_b64encode(json.dumps(invalid).encode()).decode()
    with override_settings(OWNER_SUPABASE_READER_CATALOG=encoded):
        response = client.get(reverse("owner_supabase_reader"))
    assert response.status_code == 503
    assert b"private_column" not in response.content
    assert b"demo.raw" not in response.content
