import base64
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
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
DUMMY_TOKEN = "sbp_fc_synthetic_fixture_token_for_testing_only"
PROJECT_REF = "m" * 20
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
            OWNER_SUPABASE_READER_MANAGEMENT_TOKEN=DUMMY_TOKEN,
            OWNER_SUPABASE_READER_PROJECTS=json.dumps({"messages": PROJECT_REF}),
        ),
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
    return reverse("owner_supabase_relation", args=["messages", "s02-reminders"])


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
    assert catalog["Referrer-Policy"] == "same-origin"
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


def provider_response(records, *, role="supabase_read_only_user", tx="on"):
    return [{"source_role": role, "transaction_mode": tx, "records": records}]


def column_record(name, kind="text", primary_key=False, native_sort=True):
    return {
        "name": name,
        "kind": kind,
        "primary_key": primary_key,
        "native_sort": native_sort,
    }


def mock_transport(handler):
    make_client = httpx.Client
    return patch.object(
        reader.httpx,
        "Client",
        side_effect=lambda **options: make_client(
            transport=httpx.MockTransport(handler), **options
        ),
    )


def test_all_catalogued_columns_and_rows_available_to_the_owner():
    client = google_callback()
    source_calls = []
    row = {"id": "42", "notes": "<script>alert(1)</script>\nسطر ثانٍ", "details": '{"full":123}'}

    def consume(request):
        payload = json.loads(request.content)
        source_calls.append(payload)
        assert (
            request.url
            == f"https://api.supabase.com/v1/projects/{PROJECT_REF}/database/query/read-only"
        )
        assert request.headers["authorization"] == f"Bearer {DUMMY_TOKEN}"
        assert request.method == "POST"
        assert "transaction_read_only" in payload["query"]
        assert "disable_statement_timeout" not in payload
        if "pg_catalog.pg_attribute" in payload["query"]:
            assert payload["parameters"] == ["public", "sample_private", "r"]
            return httpx.Response(
                201,
                json=provider_response(
                    [
                        column_record("id", "bigint", primary_key=True),
                        column_record("notes"),
                        column_record("details", "jsonb", native_sort=False),
                    ]
                ),
            )
        return httpx.Response(201, json=provider_response([row]))

    url = reverse("owner_supabase_relation", args=["messages", "public--sample_private"])
    with mock_transport(consume):
        response = client.post(
            url,
            {
                "intent": "browse",
                "q": "أحمد 'special'",
                "order": "details",
                "direction": "desc",
                "page": 2,
                "size": 10,
            },
        )
    assert response.status_code == 200
    assert len(source_calls) == 2
    statement = source_calls[1]["query"]
    assert source_calls[1]["parameters"] == ["أحمد 'special'", 11, 10]
    assert "أحمد" not in statement
    assert 'FROM "public"."sample_private" AS source_row' in statement
    assert 'CAST("source_row"."details" AS text) COLLATE "C" DESC' in statement
    assert '"source_row"."id"' in statement
    assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in response.content
    assert b"<script>alert(1)</script>" not in response.content
    assert b"&quot;full&quot;" in response.content
    assert DUMMY_TOKEN not in response.content.decode()
    assert "no-store" in response["Cache-Control"] and "private" in response["Cache-Control"]


def test_only_catalogured_relations_and_safe_requests_can_query_the_provider():
    client = google_callback()
    with patch.object(reader, "_query") as call:
        for bad in (
            {"sql": "select 1"},
            {"relation": "other"},
            {"something": "off"},
        ):
            assert client.get(reminder_url(), bad).status_code == 400
        for bad_url in (
            reverse("owner_supabase_relation", args=["messages", "outside"]),
            reverse("owner_supabase_relation", args=["absent", "outside"]),
            reverse("owner_supabase_relation", args=["gold", "outside"]),
        ):
            assert client.get(bad_url).status_code == 404
        for verb in ("post", "put", "patch", "delete"):
            assert getattr(client, verb)(reminder_url()).status_code == 405
        assert client.head(reminder_url()).status_code == 200
        call.assert_not_called()


@pytest.mark.parametrize(
    "options",
    [
        {"order": 'id"; DROP TABLE users;--'},
        {"size": "999"},
        {"page": "2147483648"},
        {"page": "0"},
        {"q": "x" * 101},
        {"q": "x\x00y"},
    ],
)
def test_invalid_filters_do_not_read_rows(options):
    client = google_callback()
    with (
        patch.object(
            reader, "columns", return_value=(reader.ReaderColumn("state", "text", False, True),)
        ),
        patch.object(reader, "read_page") as read,
    ):
        assert client.post(reminder_url(), {"intent": "browse", **options}).status_code == 400
        read.assert_not_called()


def test_row_search_rejects_requests_without_csrf_and_keeps_search_terms_out_of_urls():
    owner = google_callback()
    client = Client(enforce_csrf_checks=True)
    client.cookies = owner.cookies
    with patch.object(reader, "_query") as query:
        assert client.post(reminder_url(), {"intent": "browse", "q": "a name"}).status_code == 403
        assert client.get(reminder_url(), {"q": "a name"}).status_code == 400
        query.assert_not_called()


def test_https_browse_form_accepts_only_same_origin_with_valid_csrf():
    owner = google_callback()
    client = Client(enforce_csrf_checks=True)
    client.cookies = owner.cookies
    column = reader.ReaderColumn("state", "text", False, True)
    with (
        patch.object(reader, "columns", return_value=(column,)),
        patch.object(reader, "read_page", return_value=reader.ReaderPage((), False)) as read,
    ):
        page = client.get(reminder_url(), secure=True)
        assert page["Referrer-Policy"] == "same-origin"
        token = client.cookies["csrftoken"].value
        fields = {"intent": "browse", "q": "sample", "csrfmiddlewaretoken": token}
        read.reset_mock()
        for origin in ("null", "https://other.example.test"):
            response = client.post(reminder_url(), fields, secure=True, headers={"origin": origin})
            assert response.status_code == 403
        read.assert_not_called()
        response = client.post(
            reminder_url(), fields, secure=True, headers={"origin": "https://testserver"}
        )
        assert response.status_code == 200
        assert read.call_args.kwargs["query"] == "sample"


def test_page_sizes_and_unrestricted_page_navigation():
    selected = (reader.ReaderColumn("state", "text", False, True),)
    with patch.object(
        reader, "_query", return_value=[{"state": str(i)} for i in range(11)]
    ) as call:
        result = reader.read_page(
            "messages",
            "s02-reminders",
            selected,
            query="",
            sort="",
            descending=False,
            page=41,
            page_size=10,
        )
    assert result.has_next and len(result.rows) == 10
    assert call.call_args.args[-1] == ["", 11, 400]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(201, json=provider_response([{"state": "secret details"}], role="postgres")),
        httpx.Response(201, json=provider_response([{"state": "secret details"}], tx="off")),
        httpx.Response(201, text="secret details"),
        httpx.Response(302, headers={"Location": "https://wrong.example.test/"}),
        httpx.Response(429, text="secret details"),
        httpx.Response(403, text="secret details"),
    ],
)
def test_provider_errors_and_read_only_attestation_stop_data_display(response):
    client = google_callback()
    with mock_transport(lambda request: response) as transport:
        result = client.get(reminder_url())
    assert result.status_code == 503
    assert b"secret details" not in result.content
    assert transport.call_count == 1


def test_large_response_stops_and_offers_smaller_pages(monkeypatch):
    client = google_callback()
    monkeypatch.setattr(reader, "_MAX_RESPONSE_BYTES", 1024)
    with mock_transport(lambda request: httpx.Response(201, content=b"x" * 1100)):
        with pytest.raises(reader.ReaderPageTooLarge):
            reader._query("messages", "SELECT 1", [])
    with (
        patch.object(
            reader, "columns", return_value=(reader.ReaderColumn("state", "text", False, True),)
        ),
        patch.object(reader, "read_page", side_effect=reader.ReaderPageTooLarge),
    ):
        result = client.get(reminder_url())
    assert result.status_code == 422
    assert b'value="1"' in result.content


def test_expires_or_missing_credential_keeps_the_catalog_available():
    client = google_callback()
    with override_settings(OWNER_SUPABASE_READER_MANAGEMENT_TOKEN=""):
        assert client.get(reverse("owner_supabase_reader")).status_code == 200
        with patch.object(reader, "_query") as query:
            response = client.get(reminder_url())
            assert response.status_code == 200
            assert b"supabase-row-form" not in response.content
            query.assert_not_called()
    with override_settings(OWNER_SUPABASE_READER_ENABLED=False):
        assert client.get(reverse("owner_supabase_reader")).status_code == 404


def test_catalog_rejects_packed_rows_and_relations_with_injected_identifiers():
    for bad in (
        [["sample", "Sample", True, [["relation", "public", "table", "r", {"secret": "row"}]]]],
        [["sample", "Sample", True, [["relation", "public;--", "table", "r"]]]],
    ):
        with pytest.raises(reader.ReaderUnavailable):
            reader._decode_catalog(base64.urlsafe_b64encode(json.dumps(bad).encode()).decode())
    with override_settings(OWNER_SUPABASE_READER_PROJECTS='{"messages":"wrong.host.com/path"}'):
        assert not reader.reader_configured("messages")


def test_favorites_are_saved_per_owner_and_separate_matching_relation_names():
    client = google_callback()
    second_project = [
        "mail",
        "مشروع آخر",
        True,
        [["s02-reminders", "other_schema", "sample_reminders", "v"]],
    ]
    catalog = base64.urlsafe_b64encode(
        json.dumps([*TEST_CATALOG, second_project]).encode()
    ).decode()
    other_relation = reverse("owner_supabase_relation", args=["mail", "s02-reminders"])
    with override_settings(OWNER_SUPABASE_READER_CATALOG=catalog):
        for url in (reminder_url(), reminder_url(), other_relation):
            answer = client.post(url, {"intent": "favorite", "favorite": "yes"})
            assert answer.status_code == 302

        refreshed = Client()
        refreshed.cookies = client.cookies
        page = refreshed.get(reverse("owner_supabase_reader"))
        body = page.content.decode()
        section = body.split('id="supabase-favorites-title"', 1)[1].split("</section>", 1)[0]
        assert section.count("test_projections.sample_reminders") == 1
        assert section.count("other_schema.sample_reminders") == 1
        assert "مشروع آخر" in section

        client.post(reminder_url(), {"intent": "favorite", "favorite": "no"})
        section = refreshed.get(reverse("owner_supabase_reader")).content.decode()
        section = section.split('id="supabase-favorites-title"', 1)[1].split("</section>", 1)[0]
        assert "test_projections.sample_reminders" not in section
        assert "other_schema.sample_reminders" in section


def test_favorites_and_row_tools_reject_manager_access():
    from apps.core.models import OwnerSupabaseFavorite

    manager_email = "favorite-manager@example.test"
    OperationsManager.objects.create(email=manager_email, full_operations=True)
    client = google_callback(manager_email, subject="favorite-manager")
    with patch.object(reader, "_query") as provider:
        for intent, fields in (
            ("favorite", {"favorite": "yes"}),
            ("stats", {}),
            ("values", {"column": "state"}),
        ):
            assert client.post(reminder_url(), {"intent": intent, **fields}).status_code == 403
        provider.assert_not_called()
    assert not OwnerSupabaseFavorite.objects.exists()


@pytest.mark.parametrize(("form", "size"), [({}, 100), ({"size": 200}, 200), ({"size": 25}, 25)])
def test_row_page_default_and_available_large_sizes(form, size):
    client = google_callback()
    columns = (reader.ReaderColumn("state", "text", False, True),)
    with (
        patch.object(reader, "columns", return_value=columns),
        patch.object(reader, "read_page", return_value=reader.ReaderPage((), False)) as page,
    ):
        result = client.get(reminder_url(), form)
        assert result.status_code == 200
        assert page.call_args.kwargs["page_size"] == size
        assert b'value="200"' in result.content


def test_exact_column_filter_is_bound_before_page_and_can_be_removed():
    client = google_callback()
    columns = (reader.ReaderColumn("state", "text", False, True),)
    sql_values = []
    with (
        patch.object(reader, "columns", return_value=columns),
        patch.object(reader, "_query", return_value=[{"state": "waiting"}]) as query,
    ):
        fields = {
            "intent": "browse",
            "column": "state",
            "operator": "exact",
            "value": "waiting",
            "page": 2,
        }
        assert client.post(reminder_url(), fields).status_code == 200
        _, statement, parameters = query.call_args.args
        assert 'CAST("source_row"."state" AS text) = $2::text' in statement
        assert statement.index("= $2::text") < statement.index("LIMIT")
        assert parameters == ["", "waiting", 101, 100]
        sql_values.extend(parameters)
        assert client.post(reminder_url(), {**fields, "clear": 1}).status_code == 200
        assert query.call_args.args[-1] == ["", 101, 0]
        assert (
            client.post(reminder_url(), {**fields, "column": "injected_column"}).status_code == 400
        )
    assert "waiting" in sql_values


@pytest.mark.parametrize(
    ("operator", "sql_operator"), [("null", "IS NULL"), ("not_null", "IS NOT NULL")]
)
def test_null_filters_keep_values_out_of_the_statement(operator, sql_operator):
    columns = (reader.ReaderColumn("state", "text", False, True),)
    with patch.object(reader, "_query", return_value=[]) as query:
        reader.read_page(
            "messages",
            "s02-reminders",
            columns,
            query="",
            sort="",
            descending=False,
            page=1,
            page_size=100,
            column_filter=reader.RowFilter("state", operator, "unused"),
        )
    assert f'"source_row"."state" {sql_operator}' in query.call_args.args[1]
    assert query.call_args.args[2] == ["", 101, 0]


def test_distinct_values_and_stats_only_for_valid_columns_with_same_filter():
    client = google_callback()
    columns = (reader.ReaderColumn("state", "text", False, True),)
    with (
        patch.object(reader, "columns", return_value=columns),
        patch.object(reader, "_query") as query,
    ):
        query.return_value = [{"value": value} for value in ("cancelled", "complete", "waiting")]
        values = client.post(reminder_url(), {"intent": "values", "column": "state"})
        assert values.json() == {"values": ["cancelled", "complete", "waiting"], "more": False}
        assert "SELECT DISTINCT" in query.call_args.args[1]
        assert "no-store" in values["Cache-Control"]
        query.reset_mock()
        assert (
            client.post(reminder_url(), {"intent": "values", "column": "invented"}).status_code
            == 400
        )
        query.assert_not_called()
        query.return_value = [{"total": 1750, "matches": 130}]
        count = client.post(
            reminder_url(),
            {"intent": "stats", "column": "state", "operator": "exact", "value": "waiting"},
        )
        assert count.json() == {
            "total": {"value": 1750, "kind": "exact"},
            "matches": {"value": 130, "kind": "exact"},
        }
        assert query.call_args.args[-1] == ["", "waiting"]


def test_counts_make_estimates_and_lower_bounds_explicit():
    columns = (reader.ReaderColumn("state", "text", False, True),)
    with patch.object(
        reader,
        "_query",
        side_effect=[
            [{"total": reader.COUNT_LIMIT + 1, "matches": reader.COUNT_LIMIT + 1}],
            [{"estimate": 100_000}],
        ],
    ):
        counts = reader.row_counts(
            "messages",
            "s02-reminders",
            columns,
            query="",
            column_filter=reader.RowFilter("state", "exact", "waiting"),
        )
    assert counts == {
        "total": {"value": 100_000, "kind": "estimate"},
        "matches": {"value": reader.COUNT_LIMIT + 1, "kind": "at_least"},
    }
