"""Guest classification chosen by staff for a new booking."""

from django import forms
from django.db import models


class AdminGuestKind(models.TextChoices):
    RETURNING = "RETURNING", "ضيف عائد"
    KNOWN = "KNOWN", "ضيف معروف"
    NEW = "NEW", "ضيف جديد"


GUEST_KIND_NOTE_PATTERN = r"GUEST01:(?:" + "|".join(AdminGuestKind.values) + ")"


def admin_guest_kind_field():
    return forms.ChoiceField(
        label="نوع الضيف",
        choices=[("", "اختر نوع الضيف"), *AdminGuestKind.choices],
        required=True,
    )


def with_guest_kind(host_note, guest_kind):
    if not guest_kind:
        return host_note
    marker = f"GUEST01:{AdminGuestKind(guest_kind).value}"
    return f"{host_note}\n{marker}" if host_note else marker
