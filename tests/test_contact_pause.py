from unittest.mock import patch

import pytest
from django.test import Client

from apps.core.models import ContactMessage, SitePage
from tests.test_public_copy_contact_phone import data

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_unpublished_contact_rejects_get_and_valid_direct_post_without_side_effects(language):
    SitePage.objects.filter(slug="contact").update(is_published=False)
    count = ContactMessage.objects.count()
    with patch("apps.notifications.services.events.handle_contact_created") as notify:
        client = Client()
        assert client.get(f"/{language}/contact/").status_code == 404
        assert client.post(f"/{language}/contact/", data()).status_code == 404
        assert ContactMessage.objects.count() == count
        notify.assert_not_called()


def test_publishing_contact_again_restores_the_original_submission_path():
    SitePage.objects.filter(slug="contact").update(is_published=True)
    with patch("apps.notifications.services.events.handle_contact_created"):
        assert Client().post("/ar/contact/", data()).status_code == 302
    assert ContactMessage.objects.filter(email="guest@example.invalid").count() == 1
