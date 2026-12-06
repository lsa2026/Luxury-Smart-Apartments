"""Synthetic multilingual inbox/lease tests; no model, email or guest provider."""

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier

import pytest
from django.db import close_old_connections, connection
from django.urls import reverse
from django.utils import timezone

from apps.core.contact_translation import source_hash, translations_for
from apps.core.models import ContactAIDraft, ContactReply
from apps.notifications.models import EmailDelivery
from tests import test_contact_workspace as workspace
from tests.test_contact_draft_api import TOKEN, api
from tests.test_phase9_notifications import make_contact

client = workspace.client
owner = workspace.owner
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def sama_settings(settings):
    settings.SAMA_BOOKING_ENABLED = True
    settings.SAMA_BOOKING_KEY_SHA256 = hashlib.sha256(TOKEN.encode()).hexdigest()


def complete(client, item, **overrides):
    return api(
        client,
        "complete",
        {
            "id": item["id"],
            "lease": item["lease"],
            "body": "مرحبًا، أود معرفة السعر.",
            "status": "ready",
            "detected_language": "hr",
            "detected_language_name_ar": "الكرواتية",
            "translated_subject": "سؤال عن الأسعار",
            **overrides,
        },
    )


def test_inbox_queues_one_cached_translation_without_changing_status_or_sending(client):
    contact = make_contact(message="Zdravo, htio sam znati vašu cijenu.")
    url = reverse("admin:core_contactmessage_changelist")
    for _ in range(2):
        assert client.get(url).status_code == 200
    job = ContactAIDraft.objects.get()
    assert job.purpose == "translation" and job.language == "ar"
    item = api(client, "claim", {}).json()["draft"]
    assert set(item) == {"id", "lease", "subject", "message", "language", "purpose", "instructions"}
    assert item["purpose"] == "translation" and item["message"] == contact.message
    assert complete(client, item).status_code == 200
    html = client.get(url).content.decode()
    assert "مرحبًا، أود معرفة السعر." in html and contact.message in html
    assert "سؤال عن الأسعار" in html
    assert ContactAIDraft.objects.count() == 1
    contact.refresh_from_db()
    assert contact.status == "new"
    assert not EmailDelivery.objects.exists() and not ContactReply.objects.exists()


@pytest.mark.parametrize(
    "language,question,reply",
    [
        ("ja", "料金を教えてください。", "ご希望の日程をお知らせください。"),
        ("hr", "Želim znati cijenu.", "Molimo navedite datume boravka."),
        ("hy", "Կցանկանայի իմանալ գինը։", "Խնդրում ենք նշել ժամկետները։"),
        ("zh-Hant", "請問住宿價格？", "請提供您的入住日期。"),
        ("sw", "Ningependa kujua bei.", "Tafadhali taja tarehe za kukaa."),
        ("en", "Could you explain the price?", "Please tell us your dates."),
    ],
)
def test_reply_uses_original_question_language_even_with_arabic_ui_and_notes(
    client, language, question, reply
):
    contact = make_contact(language="ar", subject="Price enquiry", message=question)
    url = workspace.url(contact)
    page = client.get(url)
    token = page.context["reply_form"]["request_token"].value()
    assert (
        client.post(
            url,
            {
                "action": "draft",
                "request_token": token,
                "language": "ar",
                "instructions": "اطلب منه تحديد تاريخ الإقامة",
            },
        ).status_code
        == 302
    )
    item = api(client, "claim", {}).json()["draft"]
    assert item["purpose"] == "reply" and item["language"] == "auto"
    assert item["message"] == question and item["instructions"].startswith("اطلب")
    assert (
        complete(
            client,
            item,
            body=reply,
            detected_language=language,
            detected_language_name_ar="لغة السؤال",
            translated_subject="",
        ).status_code
        == 200
    )
    page = client.get(url)
    assert page.context["reply_form"]["body"].value() == reply
    assert not EmailDelivery.objects.exists()
    # Explicit owner submission retains the generated Unicode body, once only.
    data = {
        "action": "send",
        "body": reply,
        "language": page.context["reply_form"]["language"].value(),
        "request_token": page.context["reply_form"]["request_token"].value(),
    }
    assert client.post(url, data).status_code == 302
    assert client.post(url, data).status_code == 302
    assert ContactReply.objects.get().body == reply
    assert EmailDelivery.objects.filter(message_type="contact_reply").count() == 1


def test_translation_body_larger_than_default_sama_limit_is_complete_not_cut(client):
    contact = make_contact(message="字" * 2000)
    client.get(workspace.url(contact))
    item = api(client, "claim", {}).json()["draft"]
    text = "سؤال مترجم كامل. " * 300
    assert len(json.dumps({"body": text}).encode()) > 8192
    assert complete(client, item, body=text).status_code == 200
    assert ContactAIDraft.objects.get().body == text.strip()


@pytest.mark.parametrize("change", ["source", "owner", "lease"])
def test_changed_source_owner_or_lease_cannot_complete_translation(client, owner, change):
    contact = make_contact()
    client.get(workspace.url(contact))
    item = api(client, "claim", {}).json()["draft"]
    if change == "source":
        contact.message = "Changed question"
        contact.save(update_fields=["message"])
    elif change == "owner":
        owner.is_active = False
        owner.save(update_fields=["is_active"])
    else:
        item["lease"] = "00000000-0000-4000-8000-000000000000"
    assert complete(client, item).status_code == 409
    assert not ContactAIDraft.objects.filter(status="ready").exists()
    assert not EmailDelivery.objects.exists()


@pytest.mark.parametrize(
    "metadata",
    [
        {"detected_language": "not a language"},
        {"detected_language": "auto"},
        {"detected_language_name_ar": ""},
        {"detected_language_name_ar": "Croatian"},
        {"translated_subject": ""},
        {"body": "ع" * 8001},
        {"send": True},
    ],
)
def test_invalid_or_extra_translation_fields_are_rejected(client, metadata):
    contact = make_contact()
    client.get(workspace.url(contact))
    item = api(client, "claim", {}).json()["draft"]
    assert complete(client, item, **metadata).status_code == 400
    assert not ContactAIDraft.objects.filter(status="ready").exists()


def test_legacy_explicit_language_draft_keeps_old_six_and_four_key_wire(client, owner):
    contact = make_contact()
    ContactAIDraft.objects.create(
        contact=contact, requested_by=owner, language="en", source_hash=source_hash(contact)
    )
    item = api(client, "claim", {}).json()["draft"]
    assert len(item) == 6 and "purpose" not in item
    assert (
        api(
            client,
            "complete",
            {
                "id": item["id"],
                "lease": item["lease"],
                "body": "Legacy draft only",
                "status": "ready",
            },
        ).status_code
        == 200
    )


def test_view_does_not_expire_translation_waiting_behind_other_visible_messages(client):
    contact = make_contact()
    client.get(workspace.url(contact))
    job = ContactAIDraft.objects.get()
    ContactAIDraft.objects.filter(pk=job.pk).update(
        created_at=timezone.now() - timedelta(minutes=4)
    )
    client.get(workspace.url(contact))
    job.refresh_from_db()
    assert job.status == "pending"
    assert api(client, "claim", {}).json()["draft"]["id"] == str(job.pk)


def test_unknown_primary_language_cannot_become_ready_reply(client, owner):
    contact = make_contact()
    ContactAIDraft.objects.create(
        contact=contact, requested_by=owner, language="auto", source_hash=source_hash(contact)
    )
    item = api(client, "claim", {}).json()["draft"]
    assert complete(client, item, detected_language="und-Latn").status_code == 400


def test_changed_question_gets_new_translation_and_old_callback_cannot_overwrite(client):
    contact = make_contact()
    client.get(workspace.url(contact))
    old = api(client, "claim", {}).json()["draft"]
    contact.message = "A new different question"
    contact.save(update_fields=["message"])
    client.get(workspace.url(contact))
    assert complete(client, old).status_code == 409
    fresh = api(client, "claim", {}).json()["draft"]
    assert fresh["id"] != old["id"] and fresh["message"] == contact.message
    assert complete(client, fresh, body="سؤال جديد مختلف").status_code == 200
    assert client.get(workspace.url(contact)).context["translation"].body == "سؤال جديد مختلف"


def test_ready_translation_is_escaped_and_does_not_become_a_reply(client):
    contact = make_contact()
    client.get(workspace.url(contact))
    item = api(client, "claim", {}).json()["draft"]
    assert complete(client, item, body="ترجمة <script>unsafe</script>").status_code == 200
    page = client.get(workspace.url(contact))
    assert page.context["reply_form"]["body"].value() == ""
    assert "&lt;script&gt;" in page.content.decode()
    assert "<script>unsafe" not in page.content.decode()


def test_translation_poll_is_private_and_does_not_mark_contact_read_or_return_identity(client):
    contact = make_contact(message="私の質問", email="private@example.invalid")
    url = workspace.url(contact) + "?translation_status=1"
    pending = client.get(url)
    assert pending.status_code == 200 and "no-store" in pending["Cache-Control"]
    assert set(pending.json()) == {"translations", "draft"}
    assert pending.json()["draft"] is None
    item = api(client, "claim", {}).json()["draft"]
    assert complete(client, item, body="سؤالي", detected_language="ja").status_code == 200
    result = client.get(url).json()["translations"][0]
    assert result["body"] == "سؤالي" and result["status"] == "ready"
    assert "email" not in result and "message" not in result and "name" not in result
    assert contact.email not in json.dumps(result)
    contact.refresh_from_db()
    assert contact.status == "new" and not EmailDelivery.objects.exists()


def test_translation_requires_owner_and_failed_retry_rejects_old_lease(client):
    from django.test import Client

    contact = make_contact()
    assert Client().get(workspace.url(contact) + "?translation_status=1").status_code == 302
    assert not ContactAIDraft.objects.exists()
    page = client.get(workspace.url(contact))
    old = api(client, "claim", {}).json()["draft"]
    assert (
        api(
            client,
            "complete",
            {"id": old["id"], "lease": old["lease"], "body": "", "status": "failed"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            workspace.url(contact),
            {
                "action": "translate",
                "request_token": page.context["reply_form"]["request_token"].value(),
            },
        ).status_code
        == 302
    )
    assert complete(client, old).status_code == 409
    fresh = api(client, "claim", {}).json()["draft"]
    assert fresh["id"] == old["id"] and fresh["lease"] != old["lease"]
    assert complete(client, fresh).status_code == 200


@pytest.mark.django_db(transaction=True)
def test_concurrent_owner_views_keep_one_translation_per_current_source(owner):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL uniqueness under concurrency")
    contact = make_contact()
    barrier = Barrier(2)

    def queue(_):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return translations_for([contact], owner)[contact.pk].pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(queue, range(2)))
    assert ids[0] == ids[1] and ContactAIDraft.objects.count() == 1


def test_export_actual_synthetic_source_claim_and_completion_fixture(client):
    contact = make_contact(subject="Price enquiry", message="料金を教えてください。", language="ar")
    page = client.get(workspace.url(contact))
    token = page.context["reply_form"]["request_token"].value()
    client.post(
        workspace.url(contact),
        {"action": "draft", "request_token": token, "instructions": "اطلب تحديد تاريخ الإقامة"},
    )
    reply = api(client, "claim", {}).json()
    reply_body = {
        "id": reply["draft"]["id"],
        "lease": reply["draft"]["lease"],
        "status": "ready",
        "body": "ご希望の日程をお知らせください。",
        "detected_language": "ja",
        "detected_language_name_ar": "اليابانية",
        "translated_subject": "",
    }
    assert api(client, "complete", reply_body).json()["code"] == "completed"
    translation = api(client, "claim", {}).json()
    translation_body = {
        "id": translation["draft"]["id"],
        "lease": translation["draft"]["lease"],
        "status": "ready",
        "body": "أرجو إخباري بالسعر.",
        "detected_language": "ja",
        "detected_language_name_ar": "اليابانية",
        "translated_subject": "استفسار عن السعر",
    }
    assert api(client, "complete", translation_body).json()["code"] == "completed"
    target = os.environ.get("LSA_CONTACT_TRANSLATION_FIXTURE_DIR")
    if target:
        folder = Path(target)
        folder.mkdir(parents=True, exist_ok=True)
        for name, claim, completed in (
            ("reply", reply, reply_body),
            ("translation", translation, translation_body),
        ):
            (folder / f"{name}.json").write_text(
                json.dumps(
                    {
                        "synthetic_only": True,
                        "claim": claim,
                        "complete": completed,
                        "result": {"code": "completed"},
                        "email_or_provider_send": False,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf8",
            )
