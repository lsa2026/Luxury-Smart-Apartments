"""Privacy-conscious operational notification, email, and audit records."""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

internal_path_validator = RegexValidator(
    regex=r"^/(?!/)[^\s]*$",
    message="Action URL must be a relative internal path.",
)


class Notification(models.Model):
    class Type(models.TextChoices):
        CONTACT_MESSAGE_RECEIVED = "contact_message_received", _("Contact message")
        BOOKING_INTENT_CREATED = "booking_intent_created", _("Booking request")
        BOOKING_PRICE_CHANGED = "booking_price_changed", _("Price changed")
        BOOKING_UNAVAILABLE = "booking_unavailable", _("Property unavailable")
        MODIFICATION_REQUESTED = "modification_requested", _("Modification request")
        CANCELLATION_REQUESTED = "cancellation_requested", _("Cancellation request")
        HOSTAWAY_SYNC_FAILED = "hostaway_sync_failed", _("Sync failure")
        WEBHOOK_FAILED = "webhook_failed", _("Webhook failure")
        RESERVATION_UNKNOWN = "reservation_unknown", _("Unconfirmed booking")
        REFUND_DUE = "refund_due", _("Refund owed to a guest")
        SYSTEM_WARNING = "system_warning", _("System warning")

    class Audience(models.TextChoices):
        ADMIN = "admin", _("Administration")
        USER = "user", _("Used")

    class Severity(models.TextChoices):
        INFO = "info", _("Info")
        SUCCESS = "success", _("Success")
        WARNING = "warning", _("Warning")
        ERROR = "error", _("Error")

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        ARCHIVED = "archived", _("Archived")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    notification_type = models.CharField(max_length=50, choices=Type.choices)
    audience_type = models.CharField(max_length=20, choices=Audience.choices)
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="operational_notifications",
    )
    title_ar = models.CharField(max_length=200)
    title_en = models.CharField(max_length=200)
    message_ar = models.CharField(max_length=500)
    message_en = models.CharField(max_length=500)
    action_url = models.CharField(
        max_length=500,
        blank=True,
        validators=[internal_path_validator],
    )
    severity = models.CharField(
        max_length=20,
        choices=Severity.choices,
        default=Severity.INFO,
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    related_object_type = models.CharField(max_length=80, blank=True)
    related_object_reference = models.CharField(max_length=100, blank=True)
    idempotency_key = models.CharField(max_length=100, unique=True)
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "is_read", "-created_at"]),
            models.Index(fields=["notification_type", "-created_at"]),
            models.Index(fields=["recipient_user", "is_read", "-created_at"]),
            models.Index(fields=["expires_at"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(audience_type="admin") | Q(recipient_user__isnull=False),
                name="user_notification_requires_recipient",
            )
        ]
        permissions = [("manage_notification_center", "Can manage notification center")]
        verbose_name = _("Notification")
        verbose_name_plural = _("Notifications")

    def __str__(self) -> str:
        return self.title_ar or self.title_en


class EmailDelivery(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", pgettext_lazy("EmailDelivery", "Sent")
        FAILED = "failed", _("Failure")
        CANCELLED = "cancelled", pgettext_lazy("EmailDelivery", "Cancelled")
        SKIPPED = "skipped", _("Superseded")
        DISABLED = "disabled", _("Disabled")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message_type = models.CharField(max_length=80)
    recipient_hash = models.CharField(max_length=64, editable=False)
    recipient_masked = models.CharField(max_length=254, editable=False)
    recipient_source = models.CharField(max_length=40, editable=False)
    recipient_reference = models.CharField(max_length=100, editable=False)
    language = models.CharField(
        max_length=10,
        choices=(("ar", "العربية"), ("en", "English"), ("fr", "Français")),
    )
    subject = models.CharField(max_length=250)
    template_name = models.CharField(max_length=160)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    provider = models.CharField(max_length=80)
    provider_message_id = models.CharField(max_length=255, null=True, blank=True)
    idempotency_key = models.CharField(max_length=100, unique=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    last_error_code = models.CharField(max_length=100, blank=True)
    queued_at = models.DateTimeField()
    sent_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "queued_at"]),
            models.Index(fields=["message_type", "-created_at"]),
            models.Index(fields=["recipient_hash", "-created_at"]),
        ]
        verbose_name = _("Email delivery")
        verbose_name_plural = _("Email deliveries")

    def __str__(self) -> str:
        return f"{self.message_type} — {self.status}"


class WhatsAppDelivery(models.Model):
    """One auditable, non-repeatable operational WhatsApp delivery.

    The message body deliberately is not retained because it contains the
    guest details needed by the accountant.  The linked reservation and the
    provider's message identifier are enough to prove the operational action.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", pgettext_lazy("WhatsAppDelivery", "Sent")
        FAILED = "failed", _("Failure")
        DISABLED = "disabled", _("Disabled")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message_type = models.CharField(max_length=80)
    reservation = models.OneToOneField(
        "reservations.Reservation",
        on_delete=models.PROTECT,
        related_name="accounting_whatsapp_delivery",
        null=True,
        blank=True,
        editable=False,
    )
    modification_request = models.OneToOneField(
        "reservations.BookingModificationRequest",
        on_delete=models.PROTECT,
        related_name="accounting_whatsapp_delivery",
        null=True,
        blank=True,
        editable=False,
    )
    recipient_masked = models.CharField(max_length=40, editable=False)
    recipient_reference = models.CharField(max_length=100, editable=False)
    provider = models.CharField(max_length=80, default="ultramsg", editable=False)
    provider_message_id = models.CharField(max_length=255, blank=True, editable=False)
    idempotency_key = models.CharField(max_length=100, unique=True, editable=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    last_error_code = models.CharField(max_length=100, blank=True)
    queued_at = models.DateTimeField()
    sent_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "queued_at"]),
            models.Index(fields=["message_type", "-created_at"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(reservation__isnull=False) | Q(modification_request__isnull=False),
                name="whatsapp_delivery_has_subject",
            ),
        ]
        verbose_name = _("WhatsApp delivery")
        verbose_name_plural = _("WhatsApp deliveries")

    def __str__(self) -> str:
        return f"{self.message_type} — {self.status}"


class GuestInvoice(models.Model):
    """An independent, immutable issued accommodation statement, not a booking."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    hostaway_reservation_id = models.PositiveBigIntegerField(unique=True)
    snapshot = models.JSONField(default=dict)
    language = models.CharField(max_length=2, default="ar")
    number = models.CharField(max_length=40, unique=True, null=True, blank=True)
    pdf_content = models.BinaryField(blank=True, default=bytes, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    issued_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.number or f"Invoice draft {self.pk}"

    def save(self, *args, **kwargs):
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.issued_at:
                raise ValidationError("Issued invoices cannot be overwritten.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.issued_at:
            raise ValidationError("Issued invoices must be retained.")
        return super().delete(*args, **kwargs)


class GuestInvoicePresentation(models.Model):
    """Append-only restyling of a frozen invoice; original bytes remain retained."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(
        GuestInvoice, on_delete=models.PROTECT, related_name="presentations"
    )
    design_version = models.CharField(max_length=40)
    pdf_content = models.BinaryField(editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["invoice", "design_version"], name="unique_invoice_presentation"
            )
        ]

    def __str__(self):
        return f"{self.invoice_id} — {self.design_version}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Invoice presentations cannot be overwritten.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Invoice presentations must be retained.")


class GuestInvoiceDelivery(models.Model):
    """One owner-authorized recipient/channel; ambiguous results are never retried."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(GuestInvoice, on_delete=models.PROTECT, related_name="deliveries")
    presentation = models.ForeignKey(
        GuestInvoicePresentation, on_delete=models.PROTECT, null=True, blank=True
    )
    channel = models.CharField(
        max_length=10, choices=[("email", "الإيميل"), ("whatsapp", "واتساب")]
    )
    recipient = models.CharField(max_length=254)
    status = models.CharField(max_length=20, default="queued")
    attempt_count = models.PositiveIntegerField(default=0)
    error_code = models.CharField(max_length=50, blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["invoice", "channel", "recipient"], name="unique_guest_invoice_recipient"
            )
        ]

    def __str__(self):
        return f"{self.channel} — {self.status}"

    @property
    def delivery_state(self):
        """Show verified provider evidence without changing the historical API field."""
        try:
            binding = self.sma_dispatch
        except SamaInvoiceDispatch.DoesNotExist:
            return self.status
        return binding.provider_state or self.status

    @property
    def signed_send_observed(self):
        try:
            return self.sma_dispatch.receipt_history.get("send_success") is True
        except SamaInvoiceDispatch.DoesNotExist:
            return False

    @property
    def receipt_observed_at(self):
        try:
            return self.sma_dispatch.observed_at
        except SamaInvoiceDispatch.DoesNotExist:
            return None

    @property
    def error_message(self):
        # Only controlled explanations, never raw provider errors or credentials.
        return {
            "sma19_signed_delivery_failed": (
                "ورد إيصال فشل موثق؛ راجع نتيجة الناقل قبل إعادة المحاولة."
            ),
            "sma19_rejected": "رفض الناقل إرسال الفاتورة؛ لم تثبت نتيجة تسليم ناجحة.",
            "sma19_unknown": "نتيجة إرسال الفاتورة غير محسومة؛ لن يُعاد الطلب تلقائيًا.",
            "sma19_cancelled": "أُوقف طلب إرسال الفاتورة قبل الإرسال.",
            "sma19_expired": "انتهت صلاحية طلب الإرسال قبل تنفيذه؛ يلزم طلب جديد مؤهل من الإدارة.",
            "invoice_transport_review_required": (
                "طلب الفاتورة مرتبط بناقله الأصلي؛ راجع إيصالاته قبل إعادة المحاولة."
            ),
            "invoice_admission_unknown": "لم يُحسم قبول الناقل للطلب؛ لا يُعاد الإرسال تلقائيًا.",
            "invoice_authorization_unavailable": "انتهت صلاحية الإرسال أو تغيّرت صلاحية صاحبه.",
            "whatsapp_disabled": (
                "إعدادات اتصال UltraMsg غير مكتملة أو معطلة في عامل الإرسال (lsa-worker)."
            ),
            "whatsapp_rejected": (
                "رفض UltraMsg طلب المستند؛ راجع اتصال واتساب وصلاحية إعدادات الخدمة في المزوّد."
            ),
            "whatsapp_outcome_unknown": (
                "تعذر تأكيد نتيجة UltraMsg؛ راجع سجل المزوّد قبل إعادة الإرسال."
            ),
            "email_disabled": "إرسال البريد معطل في عامل الإرسال.",
            "invoice_not_issued": "الفاتورة المعتمدة أو ملفها غير متاح لعامل الإرسال.",
            "queue_acknowledgement_unknown": (
                "تعذر تأكيد إدراج الطلب في قائمة التنفيذ؛ لا تُعد الإرسال قبل المراجعة."
            ),
            "delivery_outcome_unknown": (
                "لم تُحسم نتيجة الإرسال؛ يلزم فحص سجل المزوّد قبل أي محاولة أخرى."
            ),
        }.get(self.error_code, "")


class SamaInvoiceDispatch(models.Model):
    """One private SMA19 document binding; never adopts a legacy delivery."""

    delivery = models.OneToOneField(
        GuestInvoiceDelivery, on_delete=models.PROTECT, related_name="sma_dispatch"
    )
    request_id = models.UUIDField(unique=True)
    pdf_sha256 = models.CharField(max_length=64)
    pdf_bytes = models.PositiveIntegerField()
    pdf_filename = models.CharField(max_length=150)
    recipient_sha256 = models.CharField(max_length=64)
    language = models.CharField(max_length=2)
    caption = models.TextField()
    caption_sha256 = models.CharField(max_length=64)
    source_fingerprint = models.CharField(max_length=64)
    not_before = models.DateTimeField()
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    outbox_id = models.UUIDField(null=True, blank=True, unique=True)
    provider_state = models.CharField(max_length=20, blank=True)
    provider_message_id = models.CharField(max_length=255, blank=True)
    wamid = models.CharField(max_length=255, blank=True)
    business_sender = models.CharField(max_length=32, blank=True)
    waba_id = models.CharField(max_length=32, blank=True)
    phone_id = models.CharField(max_length=32, blank=True)
    receipt_evidence_ref = models.CharField(max_length=255, blank=True)
    observed_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    proof_sha256 = models.CharField(max_length=64, blank=True)
    failure_observed = models.BooleanField(default=False)
    failure_evidence_ref = models.CharField(max_length=255, blank=True)
    admin_action = models.JSONField(default=dict, blank=True, editable=False)
    receipt_history = models.JSONField(default=dict, blank=True, editable=False)

    def __str__(self):
        return str(self.request_id)

    def save(self, *args, **kwargs):
        frozen = (
            "delivery_id",
            "request_id",
            "pdf_sha256",
            "pdf_bytes",
            "pdf_filename",
            "recipient_sha256",
            "language",
            "caption",
            "caption_sha256",
            "source_fingerprint",
            "not_before",
            "expires_at",
        )
        if self.pk and not self._state.adding:
            previous = type(self).objects.filter(pk=self.pk).values("admin_action", *frozen).first()
            if previous and (previous["admin_action"] or self.admin_action):

                def stable(value):
                    return {k: v for k, v in value.items() if k != "admission_state"}

                if (
                    not previous["admin_action"]
                    or not self.admin_action
                    or stable(previous["admin_action"]) != stable(self.admin_action)
                    or any(previous[key] != getattr(self, key) for key in frozen)
                ):
                    raise ValidationError("Administrative invoice bindings cannot be replaced.")
        super().save(*args, **kwargs)


class ManualGuestMessage(models.Model):
    """An explicit administrative copy, never an automated delivery retry."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    hostaway_reservation_id = models.PositiveBigIntegerField(db_index=True)
    purpose = models.CharField(max_length=48)
    language = models.CharField(max_length=2)
    authority = models.JSONField(default=dict, editable=False)
    source_snapshot = models.JSONField(default=dict, editable=False)
    source_fingerprint = models.CharField(max_length=64, editable=False)
    preview = models.JSONField(default=dict, editable=False)
    receipt = models.JSONField(default=dict, editable=False)
    status = models.CharField(max_length=24, default="draft", editable=False)
    error_code = models.CharField(max_length=80, blank=True, editable=False)
    internal_note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Manual guest message {self.pk}"

    def save(self, *args, **kwargs):
        if self.pk:
            old = type(self).objects.filter(pk=self.pk).first()
            fields = (
                "requested_by_id",
                "hostaway_reservation_id",
                "purpose",
                "language",
                "authority",
                "source_snapshot",
                "source_fingerprint",
            )
            if old and any(getattr(old, key) != getattr(self, key) for key in fields):
                raise ValidationError("Manual message source is immutable.")
            if old and old.confirmed_at and old.confirmed_at != self.confirmed_at:
                raise ValidationError("Manual confirmation is immutable.")
            if old and old.status not in {"draft", "previewing"} and old.preview != self.preview:
                raise ValidationError("Manual message preview is immutable.")
        super().save(*args, **kwargs)


class AuditLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=100)
    object_type = models.CharField(max_length=100)
    object_reference = models.CharField(max_length=100)
    summary = models.CharField(max_length=300)
    metadata = models.JSONField(default=dict, blank=True)
    ip_hash = models.CharField(max_length=64, null=True, blank=True, editable=False)
    user_agent_family = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["action", "-created_at"]),
            models.Index(fields=["object_type", "object_reference"]),
            models.Index(fields=["actor_user", "-created_at"]),
            models.Index(fields=["created_at"]),
        ]
        verbose_name = _("Audit log entry")
        verbose_name_plural = _("Audit log entries")

    def __str__(self) -> str:
        return f"{self.action} — {self.object_type}"

    def save(self, *args: object, **kwargs: object) -> None:
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError("Audit logs are immutable.")
        super().save(*args, **kwargs)

    def delete(self, *args: object, **kwargs: object) -> tuple[int, dict[str, int]]:
        raise ValidationError("Audit logs are immutable.")
