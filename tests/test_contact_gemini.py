"""Site-owned direct Google generation; synthetic HTTP, no guest/provider sends."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from django.db import close_old_connections, connection
from django.utils import timezone

from apps.core import contact_generation, tasks
from apps.core.contact_generation import GenerationError, generate
from apps.core.contact_jobs import enqueue
from apps.core.contact_translation import source_hash, translations_for
from apps.core.models import ContactAIDraft, ContactReply, FAQItem
from apps.notifications.models import EmailDelivery
from tests import test_contact_workspace as workspace
from tests.test_contact_draft_api import TOKEN, api
from tests.test_phase9_notifications import make_contact

client = workspace.client
owner = workspace.owner
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def direct(settings):
    settings.CONTACT_AI_PROVIDER = "gemini"
    settings.CONTACT_GEMINI_API_KEY = "synthetic-key-not-a-real-credential"
    settings.CONTACT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def job(owner, purpose="reply", **kwargs):
    contact = make_contact(subject="Question", message="Could you tell me more?", **kwargs)
    return ContactAIDraft.objects.create(
        contact=contact,
        requested_by=owner,
        purpose=purpose,
        language="auto",
        instructions="اطلب منه تحديد الشقة",
        source_hash=source_hash(contact),
        provider="gemini",
    )


def result(purpose="reply", language="en", body="Which apartment are you interested in?"):
    return {
        "body": body,
        "detected_language": language,
        "detected_language_name_ar": "الإنجليزية",
        "translated_subject": "سؤال" if purpose == "translation" else "",
    }


def google(monkeypatch, value=None, status=200, finish="STOP", hook=None):
    calls = []
    original = httpx.Client

    def handler(request):
        calls.append(request)
        if hook:
            hook()
        return httpx.Response(
            status,
            json={
                "candidates": [
                    {
                        "finishReason": finish,
                        "content": {"parts": [{"text": json.dumps(value or result())}]},
                    }
                ]
            },
        )

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(contact_generation.httpx, "Client", client)
    return calls


@pytest.mark.parametrize(
    "purpose,language,body",
    [
        ("translation", "en", "أحتاج إلى مزيد من المعلومات."),
        ("translation", "ja", "أود معرفة الشقة المتاحة."),
        ("reply", "en", "Please tell us which apartment you mean."),
        ("reply", "fr", "Quel appartement vous intéresse ?"),
        ("reply", "ar", "ما الشقة التي ترغب بالاستفسار عنها؟"),
        ("reply", "hr", "Koji vas apartman zanima?"),
    ],
)
def test_direct_generation_finishes_once_without_send(owner, monkeypatch, purpose, language, body):
    item = job(owner, purpose)
    calls = google(monkeypatch, result(purpose, language, body))
    assert tasks.generate_contact_draft(str(item.pk)) == "ready"
    assert tasks.generate_contact_draft(str(item.pk)) == "unchanged"
    item.refresh_from_db()
    assert item.body == body and item.detected_language == language and item.completed_at
    assert len(calls) == 1
    request = calls[0]
    assert request.url.host == "generativelanguage.googleapis.com" and not request.url.query
    assert request.headers["x-goog-api-key"].startswith("synthetic")
    payload = json.loads(request.content)
    content = json.loads(payload["contents"][0]["parts"][0]["text"])
    assert set(content) == (
        {"subject", "message"}
        if purpose == "translation"
        else {"subject", "message", "manager_notes", "approved_facts"}
    )
    assert item.contact.email not in request.content.decode()
    assert "tools" not in payload and "n8n" not in str(request.url)
    assert not EmailDelivery.objects.exists() and not ContactReply.objects.exists()


def test_translation_does_not_load_business_knowledge(owner, monkeypatch):
    monkeypatch.setattr(
        contact_generation, "approved_facts", lambda: pytest.fail("translation only")
    )
    google(monkeypatch, result("translation", body="سؤال الضيف كاملًا"))
    assert generate(job(owner, "translation"))["body"] == "سؤال الضيف كاملًا"


def test_reply_uses_active_faq_not_private_or_inactive_facts(owner, monkeypatch):
    FAQItem.objects.create(question_ar="سؤال معتمد", answer_ar="جواب معتمد", is_active=True)
    FAQItem.objects.create(question_ar="خاص", answer_ar="DO_NOT_INCLUDE", is_active=False)
    calls = google(monkeypatch)
    generate(job(owner))
    payload = json.loads(calls[0].content)
    assert (
        "جواب معتمد" in calls[0].content.decode()
        and "DO_NOT_INCLUDE" not in calls[0].content.decode()
    )
    assert "ORIGINAL" in payload["systemInstruction"]["parts"][0]["text"]
    assert "Arabic manager notes" in payload["systemInstruction"]["parts"][0]["text"]


@pytest.mark.parametrize(
    "status,code",
    [(429, "rate_limited"), (403, "provider_authorization"), (503, "model_unavailable")],
)
def test_provider_errors_visible_and_no_automatic_model_retry(owner, monkeypatch, status, code):
    item = job(owner)
    calls = google(monkeypatch, status=status)
    assert tasks.generate_contact_draft(str(item.pk)) == "failed"
    item.refresh_from_db()
    assert item.error_code == code and item.completed_at and not item.body
    assert tasks.generate_contact_draft(str(item.pk)) == "unchanged" and len(calls) == 1


@pytest.mark.parametrize(
    "value,finish",
    [
        (result(body="x" * 2001), "STOP"),
        (result(), "MAX_TOKENS"),
        ({"body": "partial"}, "STOP"),
        (result(language="und"), "STOP"),
    ],
)
def test_invalid_or_truncated_result_not_exposed(owner, monkeypatch, value, finish):
    item = job(owner)
    google(monkeypatch, value, finish=finish)
    assert tasks.generate_contact_draft(str(item.pk)) == "failed"
    item.refresh_from_db()
    assert not item.body


@pytest.mark.parametrize("change", ["source", "owner", "lease"])
def test_changes_during_google_call_veto_saved_body(owner, monkeypatch, change):
    item = job(owner)

    def mutate():
        if change == "source":
            item.contact.message = "A new question"
            item.contact.save(update_fields=["message"])
        elif change == "owner":
            owner.is_active = False
            owner.save(update_fields=["is_active"])
        else:
            ContactAIDraft.objects.filter(pk=item.pk).update(lease=None)

    google(monkeypatch, hook=mutate)
    assert tasks.generate_contact_draft(str(item.pk)) in {"failed", "stale"}
    item.refresh_from_db()
    assert not item.body and item.status != "ready"


def test_new_translation_scheduled_after_commit_and_old_worker_cannot_claim(
    owner, client, monkeypatch, settings, django_capture_on_commit_callbacks
):
    import hashlib

    settings.SAMA_BOOKING_ENABLED = True
    settings.SAMA_BOOKING_KEY_SHA256 = hashlib.sha256(TOKEN.encode()).hexdigest()
    publish = Mock()
    monkeypatch.setattr(tasks.generate_contact_draft, "delay", publish)
    contact = make_contact()
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        item = translations_for([contact], owner)[contact.pk]
        assert not publish.called
    assert len(callbacks) == 1 and item.provider == "gemini"
    publish.assert_called_once_with(str(item.pk))
    assert api(client, "claim", {}).json()["code"] == "empty"


def test_pending_reply_older_than_three_minutes_stays_queued(client, owner):
    item = job(owner)
    ContactAIDraft.objects.filter(pk=item.pk).update(
        created_at=timezone.now() - timedelta(minutes=8)
    )
    response = client.get(workspace.url(item.contact))
    item.refresh_from_db()
    assert item.status == "pending" and item.started_at is None
    assert "قائمة الانتظار" in response.content.decode()


def test_broker_outage_preserves_job_and_existing_beat_recovers(
    owner, monkeypatch, django_capture_on_commit_callbacks
):
    item = job(owner)
    publish = Mock(side_effect=ConnectionError("synthetic"))
    monkeypatch.setattr(tasks.generate_contact_draft, "delay", publish)
    with django_capture_on_commit_callbacks(execute=True):
        enqueue(item)
    item.refresh_from_db()
    assert item.status == "pending"
    publish.side_effect = None
    assert tasks.recover_contact_drafts() == 1
    assert publish.call_count == 2


def test_recovery_only_times_out_started_direct_work(owner, monkeypatch):
    item = job(owner)
    active = job(owner)
    old = job(owner)
    ContactAIDraft.objects.filter(pk=active.pk).update(
        status="processing", started_at=timezone.now() - timedelta(minutes=4)
    )
    ContactAIDraft.objects.filter(pk=old.pk).update(
        provider="sma", status="processing", started_at=timezone.now() - timedelta(minutes=8)
    )
    monkeypatch.setattr(tasks.generate_contact_draft, "delay", Mock())
    assert tasks.recover_contact_drafts() == 1
    item.refresh_from_db()
    active.refresh_from_db()
    old.refresh_from_db()
    assert item.status == "pending" and active.error_code == "worker_timeout"
    assert old.status == "processing"


def test_disabled_provider_and_missing_key_cannot_call_google(owner, settings, monkeypatch):
    item = job(owner)
    monkeypatch.setattr(
        contact_generation.httpx, "Client", lambda **kw: pytest.fail("no Google call")
    )
    settings.CONTACT_AI_PROVIDER = "sma"
    assert tasks.generate_contact_draft(str(item.pk)) == "paused"
    settings.CONTACT_AI_PROVIDER = "gemini"
    settings.CONTACT_GEMINI_API_KEY = ""
    with pytest.raises(GenerationError, match="not_configured"):
        generate(item)


def test_polled_reply_body_stays_private_and_not_sent(owner, client):
    item = job(owner)
    ContactAIDraft.objects.filter(pk=item.pk).update(
        status="ready", body="Reviewed draft", detected_language="en"
    )
    response = client.get(workspace.url(item.contact) + "?translation_status=1")
    assert response.json()["draft"]["body"] == "Reviewed draft"
    assert item.contact.email not in response.content.decode()
    item.contact.refresh_from_db()
    assert item.contact.status == "new" and not EmailDelivery.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_delivery_of_same_task_issues_one_google_request(owner, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Row-lock concurrency requires PostgreSQL; exercised in CI PostgreSQL job.")
    item = job(owner)
    entered, release = Event(), Event()

    def pause():
        entered.set()
        assert release.wait(15)

    calls = google(monkeypatch, hook=pause)

    def first():
        close_old_connections()
        try:
            return tasks.generate_contact_draft(str(item.pk))
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first)
        try:
            assert entered.wait(15)
            assert tasks.generate_contact_draft(str(item.pk)) == "unchanged"
        finally:
            release.set()
        assert future.result(timeout=15) == "ready"
    assert len(calls) == 1
