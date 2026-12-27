"""Private, consented WhatsApp click evidence and a local-only Purchase projection."""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.debug import sensitive_variables

from .attribution_models import WhatsAppAdClick
from .context_processors import _consent_from_cookie

CLICK_FIELDS = ("gclid", "wbraid", "gbraid")
CLICK_TTL = timedelta(days=30)
CLICK_FORMAT = re.compile(r"[A-Za-z0-9_-]{6,512}")
logger = logging.getLogger(__name__)


def capture_enabled():
    return bool(settings.ADS_WHATSAPP_CLICK_CAPTURE_ENABLED and _cipher())


def _cipher():
    try:
        return Fernet(settings.ADS_WHATSAPP_CLICK_KEY)
    except (TypeError, ValueError):
        return None


def ad_consent(request):
    choice = _consent_from_cookie(request) or {}
    return bool(
        choice.get("analytics")
        and choice.get("whatsapp_click_storage")
        and choice.get("whatsapp_click_user_data")
        and not getattr(getattr(request, "user", None), "is_staff", False)
    )


@sensitive_variables()
def _click_digest(kind, raw):
    return salted_hmac(
        "whatsapp-ad-click-v1",
        f"{kind}:{raw}",
        secret=settings.ADS_WHATSAPP_CLICK_KEY,
        algorithm="sha256",
    ).hexdigest()


@sensitive_variables()
def record(request, params, journey, *, observed):
    if not capture_enabled() or not ad_consent(request):
        return
    ids = [
        (kind, value)
        for kind in CLICK_FIELDS
        if kind in params
        for value in (params.getlist(kind) if hasattr(params, "getlist") else [params[kind]])
    ]
    if not ids:
        return
    expires_at = min(observed + CLICK_TTL, datetime.fromisoformat(journey["expires_at"]))
    if expires_at <= observed:
        return
    conflict = len(ids) != 1
    kind, raw = ids[0]
    if not conflict and (not isinstance(raw, str) or not CLICK_FORMAT.fullmatch(raw)):
        return
    defaults = {
        "click_digest": None if conflict else _click_digest(kind, raw),
        "kind": "" if conflict else kind,
        "ciphertext": b"" if conflict else _cipher().encrypt(raw.encode("ascii")),
        "captured_at": observed,
        "expires_at": expires_at,
        "consent_version": settings.COOKIE_CONSENT_VERSION,
        "conflicted_at": observed if conflict else None,
    }
    try:
        with transaction.atomic():
            row, created = WhatsAppAdClick.objects.select_for_update().get_or_create(
                journey_hash=journey["journey_hash"],
                defaults=defaults,
            )
            if (
                not created
                and not row.revoked_at
                and not row.conflicted_at
                and (conflict or row.click_digest != defaults["click_digest"])
            ):
                row.conflicted_at = observed
                row.ciphertext = b""
                row.save(update_fields=["conflicted_at", "ciphertext"])
    except IntegrityError:
        digest = defaults["click_digest"]
        if not digest or not WhatsAppAdClick.objects.filter(click_digest=digest).exists():
            raise
        WhatsAppAdClick.objects.get_or_create(
            journey_hash=journey["journey_hash"],
            defaults={
                **defaults,
                "click_digest": None,
                "kind": "",
                "ciphertext": b"",
                "conflicted_at": observed,
            },
        )


def claim(binding, handoff):
    if not capture_enabled() or not binding.quote_id or not handoff:
        return
    try:
        with transaction.atomic():
            WhatsAppAdClick.objects.filter(
                journey_hash=handoff.journey_hash,
                captured_at__lte=handoff.created_at,
                expires_at__gt=timezone.now(),
                revoked_at__isnull=True,
                conflicted_at__isnull=True,
                consent_version=settings.COOKIE_CONSENT_VERSION,
                booking__isnull=True,
            ).update(booking=binding)
    except DatabaseError:
        logger.warning("Optional WhatsApp click evidence binding unavailable")


@transaction.atomic
def revoke(journey_hash, *, explicit=False):
    if not journey_hash:
        return
    now = timezone.now()
    if explicit and capture_enabled():
        WhatsAppAdClick.objects.get_or_create(
            journey_hash=journey_hash,
            defaults={
                "ciphertext": b"",
                "captured_at": now,
                "expires_at": now + CLICK_TTL,
                "consent_version": settings.COOKIE_CONSENT_VERSION,
                "revoked_at": now,
            },
        )
    WhatsAppAdClick.objects.filter(journey_hash=journey_hash, revoked_at__isnull=True).update(
        ciphertext=b"", revoked_at=now
    )


def purge_expired(*, limit=1000):
    expired = list(
        WhatsAppAdClick.objects.filter(expires_at__lte=timezone.now())
        .order_by("expires_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    removed, _ = WhatsAppAdClick.objects.filter(
        pk__in=expired, expires_at__lte=timezone.now()
    ).delete()
    return removed


@dataclass(frozen=True)
class PurchaseClick:
    site_alias: str
    order_id: str
    paid_at: datetime
    value: Decimal
    currency: str
    click_kind: str
    click_captured_at: datetime
    click_expires_at: datetime
    click_id: str = field(repr=False)


@sensitive_variables()
def purchase_candidate(reservation):
    """Single canonical order and original HyperPay receipt evidence, without sending."""
    from apps.payments.models import PaymentAttempt
    from apps.reservations.models import Reservation

    from .hostaway_purchase_identity import in_scope, stored_pin
    from .site_business_facts import financial_facts

    window_days = settings.ADS_WHATSAPP_CLICK_PURCHASE_WINDOW_DAYS
    if (
        not settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED
        or not capture_enabled()
        or not 1 <= window_days <= 90
        or reservation.is_test
        or not reservation.hostaway_reservation_id
        or not reservation.booking_intent_id
        or reservation.normalized_status not in Reservation.ACTIVE_STATUSES
        or not in_scope(reservation)
        or hasattr(reservation, "stay_extension")
    ):
        return None
    now = timezone.now()
    click = (
        WhatsAppAdClick.objects.select_related("booking__handoff")
        .filter(
            booking__quote_id=reservation.booking_intent.quote_id,
            booking__linkage="reference_linked",
            booking__revoked_at__isnull=True,
            booking__handoff__isnull=False,
            booking__handoff__revoked_at__isnull=True,
            consent_version=settings.COOKIE_CONSENT_VERSION,
            revoked_at__isnull=True,
            conflicted_at__isnull=True,
            expires_at__gt=now,
        )
        .first()
    )
    if not click or click.kind not in CLICK_FIELDS or not click.ciphertext:
        return None
    handoff = click.booking.handoff
    quote_created_at = reservation.booking_intent.quote.created_at
    if (
        click.journey_hash != handoff.journey_hash
        or not click.captured_at <= handoff.created_at <= quote_created_at
    ):
        return None
    attempts = list(
        PaymentAttempt.objects.filter(
            booking_intent_id=reservation.booking_intent_id,
            status=PaymentAttempt.Status.SUCCEEDED,
        ).select_related("payment_request")[:2]
    )
    if len(attempts) != 1:
        return None
    payment = attempts[0]
    if (
        payment.provider != "hyperpay"
        or payment.modification_request_id
        or (payment.payment_request_id and payment.payment_request.modification_request_id)
        or not payment.verified_at
        or not handoff.created_at <= payment.verified_at <= now
        or now - click.captured_at > timedelta(days=window_days)
    ):
        return None
    facts = financial_facts(reservation, observed=now)
    if facts["state"] != "verified" or facts["basis"] != "site_verified":
        return None
    try:
        pin = stored_pin(reservation)
        raw = _cipher().decrypt(bytes(click.ciphertext)).decode("ascii")
    except (InvalidToken, ValueError):
        return None
    if (
        not pin
        or not CLICK_FORMAT.fullmatch(raw)
        or not constant_time_compare(click.click_digest or "", _click_digest(click.kind, raw))
    ):
        return None
    return PurchaseClick(
        site_alias=pin["site_alias"],
        order_id=pin["order_id"],
        paid_at=payment.verified_at,
        value=payment.amount,
        currency=payment.currency,
        click_kind=click.kind,
        click_captured_at=click.captured_at,
        click_expires_at=click.expires_at,
        click_id=raw,
    )
