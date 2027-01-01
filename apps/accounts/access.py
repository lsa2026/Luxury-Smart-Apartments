"""Central operations authorization: one owner and scoped Google managers."""

from __future__ import annotations

from functools import wraps

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.views.decorators.cache import never_cache


def normalize_email(value: object) -> str:
    """Make email comparisons deterministic without displaying the value."""

    return str(value or "").strip().casefold()


def is_operations_owner(user: object) -> bool:
    """Return whether ``user`` may enter the private operations area.

    A successful social sign-in establishes identity only. The account still
    needs this exact business email and Django's two administrative flags.
    This deliberately keeps Google and Apple from being authority providers.
    """

    if not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False):
        return False
    if not (getattr(user, "is_staff", False) and getattr(user, "is_superuser", False)):
        return False
    if not settings.OPERATIONS_OWNER_ENFORCEMENT_ENABLED:
        return True
    return normalize_email(getattr(user, "email", "")) == settings.OPERATIONS_OWNER_EMAIL


def require_operations_owner(user: object) -> None:
    """Raise a normal Django permission denial for every non-owner account."""

    if not is_operations_owner(user):
        raise PermissionDenied


MANAGER_SESSION_KEY = "operations_google_manager"
OWNER_GOOGLE_SESSION_KEY = "operations_google_owner"


def has_owner_google_session(request) -> bool:
    """Require Google proof from this login, tied to the current owner and identity."""
    user = request.user
    if not settings.GOOGLE_SIGN_IN_ENABLED or not is_operations_owner(user):
        return False
    proof = request.session.get(OWNER_GOOGLE_SESSION_KEY)
    if not isinstance(proof, dict):
        return False
    subject = proof.get("subject")
    if (
        proof.get("user_id") != user.pk
        or proof.get("email") != normalize_email(user.email)
        or not isinstance(subject, str)
        or not subject
    ):
        return False
    from allauth.socialaccount.models import SocialAccount

    return SocialAccount.objects.filter(user=user, provider="google", uid=subject).exists()


# Explicit names, not a broad /admin/ prefix: managers never reach system tools.
MANAGER_VIEW_NAMES = frozenset(
    f"notifications:{name}"
    for name in (
        "hub",
        "guest_messages",
        "guest_message_compose",
        "guest_message_detail",
        "guest_message_media",
        "booking_list",
        "missing_booking_phones",
        "channel_collection_list",
        "channel_collection_detail",
        "channel_collection_result",
        "booking_detail",
        "guest_classification_check",
        "guest_file",
        "guest_file_for_booking",
        "updated_payment_link_preview",
        "updated_payment_link_review",
        "updated_payment_address_suggestions",
        "updated_payment_address_details",
        "morning_list",
        "morning_create",
        "morning_available_properties",
        "morning_detail",
        "morning_edit",
        "stay_extension_sources",
        "stay_extension_detail",
        "day_use_list",
        "day_use_create",
        "day_use_available_properties",
        "day_use_detail",
        "telegram_stay_activation",
        "morning_address",
        "booking_invoice",
        "manual_booking_list",
        "manual_booking_create",
        "manual_booking_detail",
        "manual_booking_available_properties",
        "manual_booking_disposal",
        "cancellation_list",
        "cancellation_detail",
        "refund_list",
        "refund_detail",
        "invoice_list",
        "invoice_detail",
        "invoice_issue",
        "invoice_pdf",
        "invoice_refresh_design",
        "invoice_send",
    )
) | {"admin_landing", "admin:login", "admin:logout"}

FULL_OPERATIONS_VIEW_NAMES = frozenset(
    {
        "notifications:channel_bookings",
        "notifications:channel_booking_detail",
        "notifications:unified_booking_create",
        "notifications:dashboard",
        "notifications:export",
        "notifications:center",
        "notifications:mark_read",
        "notifications:mark_all_read",
        "notifications:contact_inbox",
        "notifications:contact_detail",
        "admin_customers",
        "loyalty:admin",
        "loyalty:tree",
    }
)


def has_operations_access(request, *, full=False) -> bool:
    """Check the current allowlist and a server-established Google session."""
    if is_operations_owner(request.user):
        return True
    user = request.user
    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    proof = request.session.get(MANAGER_SESSION_KEY)
    email = normalize_email(user.email)
    if (
        not isinstance(proof, dict)
        or proof.get("user_id") != user.pk
        or proof.get("email") != email
        or type(proof.get("grant_id")) is not int
        or type(proof.get("version")) is not int
    ):
        return False
    from .models import OperationsManager

    grants = OperationsManager.objects.filter(
        pk=proof.get("grant_id"),
        email=email,
        is_enabled=True,
        access_version=proof.get("version"),
    )
    if full:
        grants = grants.filter(full_operations=True)
    return grants.exists()


def require_operations_access(request, *, full=False) -> None:
    if not has_operations_access(request, full=full):
        raise PermissionDenied


def operations_access_required(view):
    """Custom operations access does not grant Django staff/superuser privileges."""
    return _operations_access_required(view, full=False)


def full_operations_access_required(view):
    """Require a full operations grant for additional operational pages."""
    return _operations_access_required(view, full=True)


def _operations_access_required(view, *, full):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        authenticated = request.user.is_authenticated
        if authenticated and has_operations_access(request, full=full):
            return view(request, *args, **kwargs)
        if not authenticated or (
            full and not settings.OPERATIONS_OWNER_ENFORCEMENT_ENABLED and not request.user.is_staff
        ):
            from django.contrib.auth.views import redirect_to_login
            from django.urls import reverse

            return redirect_to_login(request.get_full_path(), reverse("admin:login"))
        raise PermissionDenied

    return never_cache(wrapped)
