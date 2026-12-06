"""Synthetic bulk selections: privacy, exact scope, deletion review and no sending."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import Client
from django.urls import reverse

from apps.core.models import ContactAIDraft, ContactMessage, ContactReply
from apps.notifications.models import AuditLog, EmailDelivery
from tests.test_phase9_notifications import make_contact

pytestmark = pytest.mark.django_db


@pytest.fixture
def inbox_client(settings):
    settings.OPERATIONS_OWNER_ENFORCEMENT_ENABLED = True
    settings.OPERATIONS_OWNER_EMAIL = "bulk-owner@example.invalid"
    owner = get_user_model().objects.create_superuser(
        username=settings.OPERATIONS_OWNER_EMAIL, email=settings.OPERATIONS_OWNER_EMAIL
    )
    client = Client()
    client.force_login(owner)
    with patch("apps.core.contact_inbox.translations_for") as translations:
        translations.side_effect = lambda rows, user: {
            row.pk: SimpleNamespace(status="ready", body="سؤال تجريبي", translated_subject="سؤال")
            for row in rows
        }
        yield client, owner
    assert not EmailDelivery.objects.exists()  # These actions never enqueue mail.


def url(query=""):
    return reverse("admin:core_contactmessage_changelist") + query


def selection(client, query="", **values):
    response = client.get(url(query))
    assert response.status_code == 200
    return {"selection_token": response.context["selection_token"], "scope": "selected", **values}


def test_selected_read_and_unread_are_exact_and_audited(inbox_client):
    client, _ = inbox_client
    first, second, untouched = [make_contact() for _ in range(3)]
    data = selection(client, selected=[first.pk, second.pk], action="read")
    assert client.post(url(), data).status_code == 302
    assert list(
        ContactMessage.objects.filter(status="read").order_by("pk").values_list("pk", flat=True)
    ) == [first.pk, second.pk]
    data = selection(client, selected=[first.pk], action="unread")
    client.post(url(), data)
    first.refresh_from_db()
    second.refresh_from_db()
    untouched.refresh_from_db()
    assert (first.status, second.status, untouched.status) == ("new", "read", "new")
    assert AuditLog.objects.get(action="contact.bulk_read").metadata["count"] == 2
    assert AuditLog.objects.get(action="contact.bulk_unread").metadata["status"] == "new"


def test_all_results_cross_pages_respect_filter_and_exclude_new_arrivals(inbox_client):
    client, _ = inbox_client
    targets = [make_contact(subject="noise", status="spam") for _ in range(31)]
    untouched = make_contact(subject="wanted", status="new")
    query = "?q=noise&status=spam"
    data = selection(client, query, scope="all", action="read")
    late = make_contact(subject="noise", status="spam")
    assert client.post(url(query), data).status_code == 302
    assert (
        ContactMessage.objects.filter(pk__in=[row.pk for row in targets], status="read").count()
        == 31
    )
    late.refresh_from_db()
    untouched.refresh_from_db()
    assert late.status == "spam" and untouched.status == "new"


@pytest.mark.parametrize(
    "change", ["no_ids", "invalid_id", "wrong_scope", "tampered", "filter_changed", "expired"]
)
def test_invalid_selection_never_changes_or_deletes(inbox_client, change):
    client, _ = inbox_client
    contact = make_contact()
    data = selection(client, selected=[contact.pk], action="delete")
    query = ""
    if change == "no_ids":
        data.pop("selected")
    elif change == "invalid_id":
        data["selected"] = ["not-a-number"]
    elif change == "wrong_scope":
        data["scope"] = "everything"
    elif change == "tampered":
        data["selection_token"] += "tampered"
    elif change == "filter_changed":
        query = "?status=new"
    if change == "expired":
        from django.core import signing

        with patch("django.core.signing.time.time", return_value=signing.time.time() + 1900):
            response = client.post(url(query), data)
    else:
        response = client.post(url(query), data)
    assert response.status_code == 302
    assert ContactMessage.objects.filter(pk=contact.pk, status="new").exists()
    assert not AuditLog.objects.filter(action__startswith="contact.bulk_").exists()


def test_selection_cannot_escape_search_or_belong_to_another_owner(inbox_client, settings):
    client, _ = inbox_client
    first = make_contact(subject="first")
    other = make_contact(subject="other")
    data = selection(client, "?q=first", selected=[first.pk, other.pk], action="read")
    assert client.post(url("?q=first"), data).status_code == 302
    assert ContactMessage.objects.filter(status="read").count() == 0
    data = selection(client, selected=[first.pk], action="read")
    alternate = get_user_model().objects.create_superuser(
        username="alternate", email="alternate@example.invalid"
    )
    settings.OPERATIONS_OWNER_EMAIL = alternate.email
    client.force_login(alternate)
    assert client.post(url(), data).status_code == 302
    assert ContactMessage.objects.filter(status="read").count() == 0


def confirm_payload(response, original):
    assert response.status_code == 200
    assert response.context["target_count"] > 0
    return {**original, "delete_confirmation": response.context["delete_confirmation"]}


def test_delete_requires_review_and_removes_only_confirmed_messages_and_drafts(inbox_client):
    client, owner = inbox_client
    first, other = make_contact(), make_contact()
    ContactAIDraft.objects.create(
        contact=first, requested_by=owner, language="ar", source_hash="a" * 64
    )
    ContactReply.objects.create(
        contact=first,
        created_by=owner,
        language="ar",
        recipient_email=first.email,
        body="draft history",
    )
    data = selection(client, selected=[first.pk], action="delete")
    preview = client.post(url(), data)
    assert ContactMessage.objects.count() == 2
    assert "لا يمكن التراجع" in preview.content.decode()
    confirmed = confirm_payload(preview, data)
    assert client.post(url(), confirmed).status_code == 302
    assert not ContactMessage.objects.filter(pk=first.pk).exists()
    assert ContactMessage.objects.filter(pk=other.pk).exists()
    assert ContactAIDraft.objects.count() == ContactReply.objects.count() == 0
    assert AuditLog.objects.get(action="contact.bulk_delete").metadata["count"] == 1
    assert client.post(url(), confirmed).status_code == 302
    assert ContactMessage.objects.filter(pk=other.pk).exists()


def test_all_delete_review_membership_change_requires_fresh_confirmation(inbox_client):
    client, _ = inbox_client
    other = make_contact(status="new")
    first = make_contact(status="spam")
    data = selection(client, "?status=spam", scope="all", action="delete")
    preview = client.post(url("?status=spam"), data)
    confirmed = confirm_payload(preview, data)
    ContactMessage.objects.filter(pk=other.pk).update(status="spam")
    revised = client.post(url("?status=spam"), confirmed)
    assert revised.status_code == 200 and revised.context["target_count"] == 2
    assert ContactMessage.objects.filter(pk__in=[first.pk, other.pk]).count() == 2


def test_delete_all_ignores_new_arrivals_and_cannot_turn_status_review_into_delete(inbox_client):
    client, _ = inbox_client
    first = make_contact()
    data = selection(client, scope="all", action="delete")
    preview = client.post(url(), data)
    late = make_contact()
    assert client.post(url(), confirm_payload(preview, data)).status_code == 302
    assert not ContactMessage.objects.filter(pk=first.pk).exists()
    assert ContactMessage.objects.filter(pk=late.pk).exists()


def test_bulk_changes_rollback_if_audit_cannot_be_saved(inbox_client):
    client, _ = inbox_client
    contact = make_contact()
    data = selection(client, selected=[contact.pk], action="read")
    with patch("apps.core.contact_bulk.record_audit", side_effect=DatabaseError):
        with pytest.raises(DatabaseError):
            client.post(url(), data)
    contact.refresh_from_db()
    assert contact.status == "new"


def test_post_only_csrf_and_owner_policy(inbox_client):
    client, owner = inbox_client
    contact = make_contact()
    data = selection(client, selected=[contact.pk], action="read")
    assert client.get(url("?action=delete&scope=all")).status_code == 200
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(owner)
    assert strict.post(url(), data).status_code == 403
    assert Client().post(url(), data).status_code == 302
    outsider = get_user_model().objects.create_superuser(
        username="outsider", email="outsider@example.invalid"
    )
    client.force_login(outsider)
    assert client.post(url(), data).status_code == 403
    contact.refresh_from_db()
    assert contact.status == "new"
