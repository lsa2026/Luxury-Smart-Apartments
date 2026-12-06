"""Private normalized source state; contains no raw guest contacts or message links."""

import uuid

from django.db import models
from django.db.models import Q

CONTROL_KEY = "site-paid-purchase-v1"


class PaidPurchaseBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    observed_at = models.DateTimeField()
    source_revision = models.CharField(max_length=40)
    checksum = models.CharField(max_length=64)
    candidate_count = models.PositiveIntegerField()
    summary = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "Private paid-source batch"


class PaidPurchaseControl(models.Model):
    key = models.CharField(max_length=32, primary_key=True)
    current_batch = models.ForeignKey(PaidPurchaseBatch, on_delete=models.PROTECT, null=True)
    lease = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    last_attempt_at = models.DateTimeField(null=True)
    last_error_code = models.CharField(max_length=40, blank=True)
    # Release controls only, never populated from contact/booking/HTTP input.
    export_enabled = models.BooleanField(default=False)
    activation_start_at = models.DateTimeField(null=True)

    def __str__(self):
        return "Private paid-source release control"


class PaidPurchaseCandidate(models.Model):
    batch = models.ForeignKey(
        PaidPurchaseBatch, on_delete=models.PROTECT, related_name="candidates"
    )
    reservation = models.ForeignKey("reservations.Reservation", on_delete=models.PROTECT)
    source_record_id = models.CharField(max_length=64)
    order_id = models.CharField(max_length=80, blank=True)
    record_state = models.CharField(max_length=24, default="withheld")
    conversion_time = models.DateTimeField(null=True)
    conversion_value = models.DecimalField(max_digits=14, decimal_places=4, null=True)
    currency_code = models.CharField(max_length=3, blank=True)
    email_sha256 = models.CharField(max_length=64, blank=True)
    phone_sha256 = models.CharField(max_length=64, blank=True)
    ad_user_data = models.CharField(max_length=10, default="unknown")
    payment_basis = models.CharField(max_length=32, blank=True)
    financial_verified = models.BooleanField(default=False)
    withheld_reasons = models.JSONField(default=list)
    source_digest = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["batch", "source_record_id"], name="paid_source_batch_identity"
            ),
            models.UniqueConstraint(
                fields=["batch", "reservation"], name="paid_source_batch_reservation"
            ),
            models.CheckConstraint(
                condition=Q(ad_user_data__in=["unknown", "granted", "denied"]),
                name="paid_source_consent_state",
            ),
            models.CheckConstraint(
                condition=Q(
                    record_state__in=[
                        "withheld",
                        "purchase",
                        "restatement_pending",
                        "retraction_pending",
                    ]
                ),
                name="paid_source_record_state",
            ),
            models.CheckConstraint(
                condition=~Q(record_state="purchase")
                | (
                    Q(
                        financial_verified=True,
                        conversion_value__gt=0,
                        conversion_time__isnull=False,
                    )
                    & ~Q(order_id="")
                    & ~Q(ad_user_data="denied")
                ),
                name="paid_source_purchase_verified",
            ),
        ]

    def __str__(self):
        return "Private paid-booking source candidate"
