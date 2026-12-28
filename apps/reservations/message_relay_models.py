"""Private source dispatch journal. No guest data or capabilities are persisted."""

import uuid

from django.db import models
from django.utils import timezone

FINANCIAL_MESSAGE_KINDS = (
    "site_capture_confirmed",
    "site_increase_paid",
    "site_cancel_refunded",
    "site_decrease_refunded",
)


class WebsiteMessageRelay(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    scenario = models.CharField(max_length=2)
    financial = models.BooleanField(default=False)
    event_id = models.UUIDField()
    stay_id = models.UUIDField()
    revision = models.CharField(max_length=64)
    recipient_epoch_id = models.UUIDField(null=True, blank=True, editable=False)
    payment_request_delivery = models.OneToOneField(
        "payments.PaymentRequestDelivery",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="ycloud_relay",
    )
    source_binding_sha256 = models.CharField(max_length=64, blank=True)
    direct_transport = models.JSONField(default=dict, db_default={}, editable=False)
    message_type = models.CharField(max_length=32)
    job_sha256 = models.CharField(max_length=64)
    source_occurred_at = models.DateTimeField()
    not_before = models.DateTimeField()
    expires_at = models.DateTimeField()
    state = models.CharField(max_length=16, default="pending")
    next_forward_at = models.DateTimeField(null=True, editable=False)
    forward_deferrals = models.PositiveSmallIntegerField(default=0, db_default=0, editable=False)
    status_check_count = models.PositiveSmallIntegerField(default=0, db_default=0, editable=False)
    next_status_check_at = models.DateTimeField(null=True, editable=False)
    request_id = models.CharField(max_length=128, blank=True)
    reason = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["scenario", "financial", "event_id", "message_type"],
                name="website_relay_event_kind_uniq",
                condition=models.Q(recipient_epoch_id__isnull=True),
            ),
            models.UniqueConstraint(
                fields=["scenario", "financial", "event_id", "message_type", "recipient_epoch_id"],
                name="website_relay_recipient_epoch_uniq",
                condition=models.Q(recipient_epoch_id__isnull=False),
            ),
            models.UniqueConstraint(
                fields=["source_binding_sha256"],
                condition=models.Q(
                    scenario="01", financial=True, message_type__in=FINANCIAL_MESSAGE_KINDS
                ),
                name="website_financial_movement_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(recipient_epoch_id__isnull=True) | models.Q(scenario="07"),
                name="website_relay_epoch_s07_only",
            ),
        ]
        indexes = [models.Index(fields=["state", "not_before"], name="website_relay_due_idx")]

    def __str__(self):
        return f"{self.scenario}:{self.id}"


class WebsiteMessageStatusRecovery(models.Model):
    """Shared admission window for automated direct status checks."""

    next_check_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f"Direct status recovery window {self.pk}"
