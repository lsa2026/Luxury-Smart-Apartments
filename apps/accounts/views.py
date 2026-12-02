"""Customer registration, sign-in, and booking dashboard."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views import View
from django.views.decorators.cache import never_cache

from apps.reservations.models import Reservation
from apps.reservations.references import booking_number
from apps.reservations.security import is_rate_limited

from .address_places import account_address_ticket
from .dashboard_copy import account_copy
from .emails import queue_verification_email, queue_welcome_email
from .forms import (
    CustomerProfileForm,
    CustomerRegistrationForm,
    EmailCodeRequestForm,
    EmailVerificationCodeForm,
)
from .history_views import history_context
from .identity import identity_transaction
from .models import CustomerProfile, GuestBookingHistory, VerifiedPhone, profile_for
from .phone_auth import allowed as phone_allowed
from .phone_auth import ready as phone_ready
from .phone_copy import phone_copy
from .services import (
    claim_reservation,
    claim_reservations_for_verified_email,
    claimable_reference,
)
from .tokens import read_verification_token, verification_code_is_valid

CLAIM_PARAM = "claim"
RESEND_RATE_LIMIT_REQUESTS = 3
RESEND_RATE_LIMIT_WINDOW = 15 * 60
# The existing email-and-password forms deliberately keep using Django's local
# backend.  Social providers register a second backend, so newly created users
# must state this explicitly when their session is created.
LOCAL_AUTH_BACKEND = "django.contrib.auth.backends.ModelBackend"
PENDING_EMAIL_CODE_USER_ID = "pending_email_code_user_id"
PENDING_EMAIL_CODE_NEXT = "pending_email_code_next"
PENDING_EMAIL_CODE_CLAIM = "pending_email_code_claim"

_VERIFICATION_COPY = {
    "ar": {
        "title": "أدخل رمز التحقق",
        "instructions": "أرسلنا رمزًا من 6 أرقام إلى بريدك الإلكتروني. أدخله هنا لتأكيد حسابك.",
        "code_label": "رمز التحقق",
        "submit": "تأكيد الحساب",
        "resend": "إرسال رمز جديد",
        "hint": "الرمز صالح لمدة 15 دقيقة. تحقق من البريد غير المرغوب فيه إذا لم يصلك.",
        "invalid": "الرمز غير صحيح أو انتهت صلاحيته. اطلب رمزًا جديدًا وحاول مرة أخرى.",
        "resent": "تم إرسال رمز تحقق جديد إلى بريدك الإلكتروني.",
    },
    "en": {
        "title": "Enter your verification code",
        "instructions": (
            "We sent a six-digit code to your email. Enter it here to confirm your account."
        ),
        "code_label": "Verification code",
        "submit": "Confirm account",
        "resend": "Send a new code",
        "hint": "The code is valid for 15 minutes. Check your spam folder if it has not arrived.",
        "invalid": "The code is incorrect or expired. Request a new code and try again.",
        "resent": "A new verification code has been sent to your email.",
    },
    "fr": {
        "title": "Saisissez votre code de vérification",
        "instructions": (
            "Nous avons envoyé un code à six chiffres à votre adresse e-mail. "
            "Saisissez-le pour confirmer votre compte."
        ),
        "code_label": "Code de vérification",
        "submit": "Confirmer le compte",
        "resend": "Envoyer un nouveau code",
        "hint": (
            "Le code est valable 15 minutes. "
            "Vérifiez vos courriers indésirables s’il n’est pas arrivé."
        ),
        "invalid": "Le code est incorrect ou expiré. Demandez un nouveau code et réessayez.",
        "resent": "Un nouveau code de vérification a été envoyé à votre adresse e-mail.",
    },
}

_EMAIL_ACCESS_COPY = {
    "ar": {
        "eyebrow": "دخول آمن",
        "title": "ادخل ببريدك الإلكتروني",
        "instructions": "سنرسل لك رمزًا من 6 أرقام. لا تحتاج إلى كلمة مرور.",
        "submit": "إرسال رمز الدخول",
        "unknown": "لا يوجد حساب بهذا البريد. أنشئ حسابًا جديدًا أولًا.",
        "sent": "أرسلنا رمز الدخول إلى بريدك الإلكتروني.",
    },
    "en": {
        "eyebrow": "Secure sign-in",
        "title": "Sign in with your email",
        "instructions": "We will send a six-digit code. No password is needed.",
        "submit": "Send sign-in code",
        "unknown": "There is no account for this email yet. Create one first.",
        "sent": "We sent a sign-in code to your email.",
    },
    "fr": {
        "eyebrow": "Connexion sécurisée",
        "title": "Connectez-vous avec votre e-mail",
        "instructions": (
            "Nous vous enverrons un code à six chiffres. Aucun mot de passe n’est nécessaire."
        ),
        "submit": "Envoyer le code de connexion",
        "unknown": "Aucun compte n’existe pour cette adresse. Créez-en un d’abord.",
        "sent": "Nous avons envoyé un code de connexion à votre adresse e-mail.",
    },
}


def _active_language(request: HttpRequest) -> str:
    return (getattr(request, "LANGUAGE_CODE", "") or "ar").split("-")[0]


def _verification_copy(request: HttpRequest) -> dict[str, str]:
    return _VERIFICATION_COPY.get(_active_language(request), _VERIFICATION_COPY["ar"])


def _email_access_copy(request: HttpRequest) -> dict[str, str]:
    return _EMAIL_ACCESS_COPY.get(_active_language(request), _EMAIL_ACCESS_COPY["ar"])


def _complete_email_verification(request: HttpRequest, user: object) -> None:
    profile = profile_for(user)
    if profile.is_email_verified:
        return
    profile.mark_verified()
    claim_reservations_for_verified_email(user)
    queue_welcome_email(user, language=_active_language(request))


def _send_verification(request: HttpRequest, user: object, *, force: bool = False) -> None:
    profile = profile_for(user)
    if profile.is_email_verified and not force:
        return
    profile.verification_sent_for = user.email
    profile.verification_sent_at = timezone.now()
    profile.save(update_fields=["verification_sent_for", "verification_sent_at", "updated_at"])
    queue_verification_email(user, language=_active_language(request))


def _start_email_code_access(
    request: HttpRequest,
    user: object,
    *,
    claim: str = "",
    next_url: str = "",
) -> None:
    """Keep only the pending identity in the session until its code is proven."""
    request.session[PENDING_EMAIL_CODE_USER_ID] = user.pk
    request.session[PENDING_EMAIL_CODE_CLAIM] = claimable_reference(request, claim)
    request.session[PENDING_EMAIL_CODE_NEXT] = next_url
    _send_verification(request, user, force=True)


def _pending_email_code_user(request: HttpRequest) -> object | None:
    if request.user.is_authenticated:
        return request.user
    user_pk = request.session.get(PENDING_EMAIL_CODE_USER_ID)
    if not user_pk:
        return None
    return get_user_model().objects.filter(pk=user_pk).first()


def _clear_pending_email_code(request: HttpRequest) -> None:
    for key in (PENDING_EMAIL_CODE_USER_ID, PENDING_EMAIL_CODE_CLAIM, PENDING_EMAIL_CODE_NEXT):
        request.session.pop(key, None)


def _claim_after_authentication(request: HttpRequest, user: object) -> None:
    """Move the booking this session proved into the account just used.

    Called for sign-up and sign-in alike, so a guest who booked first and
    registered afterwards finds the stay waiting on the dashboard instead of an
    empty page.
    """
    reference = (
        request.POST.get(CLAIM_PARAM)
        or request.GET.get(CLAIM_PARAM)
        or request.session.get(PENDING_EMAIL_CODE_CLAIM)
        or ""
    )
    reservation = claim_reservation(request, user, reference)
    if reservation is not None:
        messages.success(
            request,
            _("Booking %(reference)s is now saved to your account.")
            % {"reference": booking_number(reservation)},
        )


class RegisterView(View):
    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return redirect("accounts:dashboard")
        return render(
            request,
            "accounts/register.html",
            {
                "form": CustomerRegistrationForm(),
                "claim": claimable_reference(request, request.GET.get(CLAIM_PARAM, "")),
                "next": request.GET.get("next", ""),
            },
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return redirect("accounts:dashboard")
        form = CustomerRegistrationForm(request.POST)
        claim = request.POST.get(CLAIM_PARAM, "")
        if not form.is_valid():
            return render(
                request,
                "accounts/register.html",
                {
                    "form": form,
                    "claim": claimable_reference(request, claim),
                    "next": request.POST.get("next", ""),
                },
                status=400,
            )
        user = form.save()
        _start_email_code_access(
            request,
            user,
            claim=claim,
            next_url=request.POST.get("next", ""),
        )
        # Only promise an email the site can actually deliver. While delivery is
        # off the row is still queued, so the audit trail is unbroken and the
        # backlog sends once a provider is configured.
        messages.success(
            request,
            _("Your account is ready. Check your inbox to confirm your email address.")
            if settings.EMAIL_DELIVERY_ENABLED
            else _("Your account is ready."),
        )
        return redirect("accounts:verify_pending")


class LoginView(View):
    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return redirect("accounts:dashboard")
        return render(
            request,
            "accounts/login.html",
            {
                "form": EmailCodeRequestForm(),
                "next": request.GET.get("next", ""),
                "claim": claimable_reference(request, request.GET.get(CLAIM_PARAM, "")),
                "email_access_copy": _email_access_copy(request),
                "phone_auth_ready": phone_ready(),
                "phone_copy": phone_copy(),
            },
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return redirect("accounts:dashboard")
        form = EmailCodeRequestForm(request.POST)
        if not form.is_valid():
            return render(
                request,
                "accounts/login.html",
                {
                    "form": form,
                    "next": request.POST.get("next", ""),
                    "claim": claimable_reference(request, request.POST.get(CLAIM_PARAM, "")),
                    "email_access_copy": _email_access_copy(request),
                    "phone_auth_ready": phone_ready(),
                    "phone_copy": phone_copy(),
                },
                status=400,
            )
        email = form.cleaned_data["email"]
        user = get_user_model().objects.filter(email__iexact=email).first()
        if user is None or (user.email or "").strip().casefold() == settings.OPERATIONS_OWNER_EMAIL:
            form.add_error("email", _email_access_copy(request)["unknown"])
            return render(
                request,
                "accounts/login.html",
                {
                    "form": form,
                    "next": request.POST.get("next", ""),
                    "claim": claimable_reference(request, request.POST.get(CLAIM_PARAM, "")),
                    "email_access_copy": _email_access_copy(request),
                    "phone_auth_ready": phone_ready(),
                    "phone_copy": phone_copy(),
                },
                status=400,
            )
        _start_email_code_access(
            request,
            user,
            claim=request.POST.get(CLAIM_PARAM, ""),
            next_url=request.POST.get("next", ""),
        )
        messages.success(request, _email_access_copy(request)["sent"])
        return redirect("accounts:verify_pending")


class LogoutView(View):
    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> HttpResponse:
        logout(request)
        messages.success(request, _("You have signed out securely."))
        return redirect("core:home")


@never_cache
@login_required(login_url="accounts:login")
def dashboard(request: HttpRequest, section: str = "bookings") -> HttpResponse:
    if section == "rewards":
        from apps.loyalty.views import guest_rewards, interface_enabled

        if interface_enabled(request.user):
            return guest_rewards(request)
    if request.method not in {"GET", "POST"} or (request.method == "POST" and section == "rewards"):
        return HttpResponseNotAllowed(["GET"] if section == "rewards" else ["GET", "POST"])
    copy = account_copy(_active_language(request))
    profile = profile_for(request.user)
    profile_form = CustomerProfileForm(user=request.user, profile=profile)
    if request.method == "POST":
        # Retain legacy profile POSTs to /my-bookings/ while rendering errors
        # on the dedicated details page. Identity and booking ownership do not change.
        section = "details"
        profile_form = CustomerProfileForm(request.POST, user=request.user, profile=profile)
        if profile_form.is_valid():
            with transaction.atomic():
                locked_user = get_user_model().objects.select_for_update().get(pk=request.user.pk)
                profile = CustomerProfile.objects.select_for_update().get(pk=profile.pk)
                audit_fields = (
                    "phone",
                    "preferred_language",
                    "residence_address_line1",
                    "residence_city",
                    "residence_region",
                    "residence_postal_code",
                    "residence_country",
                )
                before = {field: getattr(profile, field) for field in audit_fields}
                before.update(first_name=locked_user.first_name, last_name=locked_user.last_name)
                request.user.first_name = profile_form.cleaned_data["first_name"]
                request.user.last_name = profile_form.cleaned_data["last_name"]
                request.user.save(update_fields=["first_name", "last_name"])
                for field in (
                    "phone",
                    "residence_address_line1",
                    "residence_city",
                    "residence_region",
                    "residence_postal_code",
                    "residence_country",
                ):
                    if field == "phone":
                        from .identity import identity_locked

                        if identity_locked(request.user) and profile.phone:
                            continue
                    setattr(profile, field, profile_form.cleaned_data[field])
                if "preferred_language" in request.POST:
                    profile.preferred_language = profile_form.cleaned_data["preferred_language"]
                profile.save()
                after = {field: getattr(profile, field) for field in audit_fields}
                after.update(first_name=request.user.first_name, last_name=request.user.last_name)
                changed = [field for field in before if before[field] != after[field]]
                if changed:
                    from uuid import uuid4

                    from apps.loyalty.events import record
                    from apps.loyalty.models import GuestEvent

                    record(
                        customer=request.user,
                        actor=request.user,
                        kind=GuestEvent.Kind.PROFILE,
                        reference=f"profile:{uuid4()}",
                        source="guest",
                        before={field: before[field] for field in changed},
                        after={field: after[field] for field in changed},
                        reason="حفظ الضيف بياناته من حسابه؛ ليس توثيقًا للجوال.",
                    )
            messages.success(request, copy["saved"])
            response = redirect("accounts:details")
            if profile.preferred_language:
                response.set_cookie(
                    settings.LANGUAGE_COOKIE_NAME,
                    profile.preferred_language,
                    max_age=settings.LANGUAGE_COOKIE_AGE,
                    path=settings.LANGUAGE_COOKIE_PATH,
                    domain=settings.LANGUAGE_COOKIE_DOMAIN,
                    secure=settings.LANGUAGE_COOKIE_SECURE,
                    httponly=settings.LANGUAGE_COOKIE_HTTPONLY,
                    samesite=settings.LANGUAGE_COOKIE_SAMESITE,
                )
            return response

    reservations = Reservation.objects.select_related("property", "booking_intent").filter(
        booking_intent__customer=request.user
    )
    today = timezone.localdate()
    closed_statuses = Reservation.CLOSED_STATUSES
    upcoming_reservations = (
        reservations.exclude(normalized_status__in=closed_statuses)
        .filter(check_out__gte=today)
        .order_by("check_in", "created_at")
    )
    past_reservations = (
        reservations.exclude(normalized_status__in=closed_statuses)
        .filter(check_out__lt=today)
        .order_by("-check_out", "-created_at")
    )
    cancelled_reservations = reservations.filter(
        normalized_status=Reservation.Status.CANCELLED,
    ).order_by("-cancelled_at", "-created_at")
    booking_filter = request.GET.get("filter", "upcoming")
    groups = {
        "upcoming": upcoming_reservations,
        "past": past_reservations,
        "cancelled": cancelled_reservations,
    }
    if booking_filter not in groups:
        booking_filter = "upcoming"
    counts = {}
    booking_page = None
    recovery_context = {}
    if section == "bookings":
        counts = reservations.aggregate(
            upcoming=Count(
                "pk", filter=~Q(normalized_status__in=closed_statuses) & Q(check_out__gte=today)
            ),
            past=Count(
                "pk", filter=~Q(normalized_status__in=closed_statuses) & Q(check_out__lt=today)
            ),
            cancelled=Count("pk", filter=Q(normalized_status=Reservation.Status.CANCELLED)),
        )
        history = (
            GuestBookingHistory.objects.select_related("property")
            .filter(
                user=request.user,
                is_visible=True,
            )
            .exclude(
                hostaway_reservation_id__in=reservations.filter(
                    hostaway_reservation_id__isnull=False
                ).values("hostaway_reservation_id")
            )
        )
        history_counts = history.aggregate(
            upcoming=Count(
                "pk", filter=~Q(normalized_status__in=closed_statuses) & Q(check_out__gte=today)
            ),
            past=Count(
                "pk", filter=~Q(normalized_status__in=closed_statuses) & Q(check_out__lt=today)
            ),
            cancelled=Count("pk", filter=Q(normalized_status=Reservation.Status.CANCELLED)),
        )
        for key in counts:
            counts[key] += history_counts[key]
        history_groups = {
            "upcoming": history.exclude(normalized_status__in=closed_statuses).filter(
                check_out__gte=today
            ),
            "past": history.exclude(normalized_status__in=closed_statuses).filter(
                check_out__lt=today
            ),
            "cancelled": history.filter(normalized_status=Reservation.Status.CANCELLED),
        }
        items = [*groups[booking_filter], *history_groups[booking_filter]]
        items.sort(
            key=lambda booking: (
                booking.check_in if booking_filter == "upcoming" else booking.check_out
            ),
            reverse=booking_filter != "upcoming",
        )
        booking_page = Paginator(items, 6).get_page(request.GET.get("page"))
        recovery_context = history_context(request.user)
    sign_in_methods = []
    if section == "details":
        from allauth.socialaccount.models import SocialAccount

        sign_in_methods = [copy["email_code"]]
        providers = set(
            SocialAccount.objects.filter(user=request.user).values_list("provider", flat=True)
        )
        sign_in_methods.extend(
            name
            for provider, name in (("google", "Google"), ("apple", "Apple"))
            if provider in providers
        )
    phone_auth_available = section == "details" and phone_ready() and phone_allowed(request.user)
    phone_binding = (
        VerifiedPhone.objects.filter(user=request.user).first() if phone_auth_available else None
    )
    if phone_binding:
        sign_in_methods.append(phone_copy()["option"])
    name = request.user.first_name.strip()
    from apps.reservations.address_places import places_enabled

    address_available = section == "details" and places_enabled()
    return render(
        request,
        "accounts/dashboard.html",
        {
            "profile": profile,
            "profile_form": profile_form,
            "upcoming_reservations": upcoming_reservations,
            "past_reservations": past_reservations,
            "cancelled_reservations": cancelled_reservations,
            "account_copy": copy,
            "account_section": section,
            "account_greeting": copy["welcome_named"] % {"name": name} if name else copy["welcome"],
            "booking_filter": booking_filter,
            "booking_counts": counts,
            "booking_page": booking_page,
            "booking_empty_heading": copy[f"empty_{booking_filter}"],
            "sign_in_methods": sign_in_methods,
            "phone_auth_available": phone_auth_available,
            "phone_copy": phone_copy() if section == "details" else {},
            "phone_binding": phone_binding,
            "address_places_enabled": address_available,
            "address_places_ticket": account_address_ticket(request) if address_available else "",
            "address_suggestions_url": reverse("accounts:address_suggestions")
            if address_available
            else "",
            "address_details_url": reverse("accounts:address_details") if address_available else "",
            "address_profile": address_available,
            **recovery_context,
        },
    )


@identity_transaction()
def verify_email(request: HttpRequest, token: str) -> HttpResponse:
    """Confirm an address from a signed link.

    Deliberately not restricted to the signed-in visitor: people open these
    links in whichever browser their mail client hands them. The signature is
    the proof, so it works from any session, and confirming an address that is
    already confirmed is treated as success rather than an error.
    """
    payload = read_verification_token(token)
    if payload is None:
        messages.error(
            request,
            _("This confirmation link is no longer valid. Request a new one."),
        )
        return redirect("accounts:verify_pending")

    user_pk, email = payload
    user = get_user_model().objects.filter(pk=user_pk).first()
    # The address must still be the one the link was issued for, otherwise an
    # old link would confirm an address the customer has since changed.
    if user is None or (user.email or "").strip().casefold() != email:
        messages.error(
            request,
            _("This confirmation link is no longer valid. Request a new one."),
        )
        return redirect("accounts:verify_pending")

    _complete_email_verification(request, user)
    messages.success(request, _("Your email address is confirmed."))
    if request.user.is_authenticated and request.user.pk == user.pk:
        return redirect("accounts:dashboard")
    return redirect("accounts:login")


def verify_pending(request: HttpRequest) -> HttpResponse:
    user = _pending_email_code_user(request)
    if user is None:
        return redirect("accounts:login")
    profile = profile_for(user)
    if request.user.is_authenticated and profile.is_email_verified:
        return redirect("accounts:dashboard")
    return render(
        request,
        "accounts/verify_pending.html",
        {
            "profile": profile,
            "pending_email": user.email,
            "verification_form": EmailVerificationCodeForm(),
            "verification_copy": _verification_copy(request),
        },
    )


@identity_transaction()
def verify_email_code(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return redirect("accounts:verify_pending")
    user = _pending_email_code_user(request)
    if user is None:
        return redirect("accounts:login")
    profile = profile_for(user)
    copy = _verification_copy(request)
    form = EmailVerificationCodeForm(request.POST)
    if (
        is_rate_limited(
            request,
            scope="account-email-verification-code",
            requests=5,
            window=settings.ACCOUNT_EMAIL_VERIFICATION_CODE_MAX_AGE_SECONDS,
        )
        or not form.is_valid()
        or not verification_code_is_valid(
            user_pk=user.pk,
            email=user.email,
            issued_at=profile.verification_sent_at,
            submitted_code=form.cleaned_data.get("code", ""),
        )
    ):
        if "code" not in form.errors:
            form.add_error("code", copy["invalid"])
        return render(
            request,
            "accounts/verify_pending.html",
            {
                "profile": profile,
                "pending_email": user.email,
                "verification_form": form,
                "verification_copy": copy,
            },
            status=400,
        )
    login(request, user, backend=LOCAL_AUTH_BACKEND)
    _complete_email_verification(request, user)
    _claim_after_authentication(request, user)
    next_url = request.session.get(PENDING_EMAIL_CODE_NEXT, "")
    _clear_pending_email_code(request)
    messages.success(request, _("Your email address is confirmed."))
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("accounts:dashboard")


def resend_verification(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return redirect("accounts:verify_pending")
    user = _pending_email_code_user(request)
    if user is None:
        return redirect("accounts:login")
    if is_rate_limited(
        request,
        scope="account-verify-resend",
        requests=RESEND_RATE_LIMIT_REQUESTS,
        window=RESEND_RATE_LIMIT_WINDOW,
    ):
        messages.error(
            request,
            _("You have asked for several links recently. Please wait a few minutes."),
        )
        return redirect("accounts:verify_pending")
    _send_verification(request, user, force=True)
    messages.success(request, _verification_copy(request)["resent"])
    return redirect("accounts:verify_pending")
