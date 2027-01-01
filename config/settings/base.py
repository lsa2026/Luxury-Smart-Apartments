"""Shared Django settings."""

from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

import environ
from django.core.exceptions import ImproperlyConfigured

from scheduler_runtime.schedule import build_beat_schedule

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    DJANGO_DEBUG=(bool, False),
    DJANGO_ALLOWED_HOSTS=(list, []),
)
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("DJANGO_SECRET_KEY")
SAMA_BOOKING_ENABLED = env.bool("SAMA_BOOKING_ENABLED", default=False)
SAMA_INVOICES_ENABLED = env.bool("SAMA_INVOICES_ENABLED", default=False)
SAMA_INVOICE_YCLOUD_ENABLED = env.bool("SAMA_INVOICE_YCLOUD_ENABLED", default=False)
ADMIN_INVOICE_YCLOUD_ENABLED = env.bool("ADMIN_INVOICE_YCLOUD_ENABLED", default=False)
ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED = env.bool("ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED", default=False)
# Direct n8n messaging is independently closed until the coordinated release.
N8N_WEBSITE_MESSAGE_KEY = env("N8N_WEBSITE_MESSAGE_KEY", default="")
N8N_WEBSITE_MESSAGES_ENABLED = env.bool("N8N_WEBSITE_MESSAGES_ENABLED", default=False)
WEBSITE_FINANCIAL_STAGE_START_AT = env("WEBSITE_FINANCIAL_STAGE_START_AT", default="")
DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED = env.bool(
    "DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED", default=False
)
N8N_WEBSITE_MESSAGES_CUTOVER_AT = env("N8N_WEBSITE_MESSAGES_CUTOVER_AT", default="")
LOYALTY_ENABLED = env.bool("LOYALTY_ENABLED", default=False)
LOYALTY_LAUNCH_AT = env("LOYALTY_LAUNCH_AT", default="")
# Stage-nine interfaces remain closed until a separately approved launch.
LOYALTY_UI_ENABLED = env.bool("LOYALTY_UI_ENABLED", default=False)
LOYALTY_MESSAGES_ENABLED = env.bool("LOYALTY_MESSAGES_ENABLED", default=False)
LOYALTY_WHATSAPP_NOTICES_ENABLED = env.bool("LOYALTY_WHATSAPP_NOTICES_ENABLED", default=False)
LOYALTY_UI_PREVIEW = env.bool("LOYALTY_UI_PREVIEW", default=False)
# A live acceptance run is explicit and bounded; empty lists allow nobody.
LOYALTY_PILOT_ONLY = env.bool("LOYALTY_PILOT_ONLY", default=False)
LOYALTY_PILOT_EMAILS = env.list("LOYALTY_PILOT_EMAILS", default=[])
LOYALTY_PILOT_BOOKING_REFERENCES = env.list("LOYALTY_PILOT_BOOKING_REFERENCES", default=[])
LOYALTY_PILOT_ALLOW_HISTORICAL = env.bool("LOYALTY_PILOT_ALLOW_HISTORICAL", default=False)
# Public launch may retain the already-posted single owner acceptance exception;
# it cannot authorise a fresh trial award or waive any other guest's stay.
LOYALTY_RETAIN_ACCEPTANCE_EXCEPTION = env.bool("LOYALTY_RETAIN_ACCEPTANCE_EXCEPTION", default=False)
LOYALTY_PILOT_STAY_EXCEPTION_REFERENCES = env.list(
    "LOYALTY_PILOT_STAY_EXCEPTION_REFERENCES", default=[]
)
LOYALTY_TERMS_APPROVED = env.bool("LOYALTY_TERMS_APPROVED", default=False)
LOYALTY_TERMS_VERSION = env("LOYALTY_TERMS_VERSION", default="")
LOYALTY_TERMS_REFERENCE = env("LOYALTY_TERMS_REFERENCE", default="")
# Cloud destination is explicit; missing credentials never select a local fallback.
LOYALTY_BACKUP_ENABLED = env.bool("LOYALTY_BACKUP_ENABLED", default=False)
LOYALTY_BACKUP_LOCAL_REHEARSAL = env.bool("LOYALTY_BACKUP_LOCAL_REHEARSAL", default=False)
LOYALTY_BACKUP_LOCAL_PATH = env("LOYALTY_BACKUP_LOCAL_PATH", default="")
LOYALTY_BACKUP_SOURCE_ID = env("LOYALTY_BACKUP_SOURCE_ID", default="")
LOYALTY_BACKUP_DATABASE_URL = env("LOYALTY_BACKUP_DATABASE_URL", default="")
LOYALTY_BACKUP_PROJECT_REF = env("LOYALTY_BACKUP_PROJECT_REF", default="")
LOYALTY_BACKUP_SSL_ROOT_CERT = env("LOYALTY_BACKUP_SSL_ROOT_CERT", default="system")
SAMA_BOOKING_KEY_SHA256 = env("SAMA_BOOKING_KEY_SHA256", default="")
DEBUG = env.bool("DJANGO_DEBUG", default=False)
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=[])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.apple",
    "allauth.socialaccount.providers.google",
    "apps.core.apps.CoreConfig",
    "apps.accounts.apps.AccountsConfig",
    "apps.loyalty.apps.LoyaltyConfig",
    "apps.properties.apps.PropertiesConfig",
    "apps.reservations.apps.ReservationsConfig",
    "apps.payments.apps.PaymentsConfig",
    "apps.integrations.apps.IntegrationsConfig",
    "apps.reviews.apps.ReviewsConfig",
    "apps.notifications.apps.NotificationsConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Serves collected static assets directly from the web process on Render,
    # which has no separate static file server.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "apps.core.middleware.GuestJourneyLanguageMiddleware",
    "django.middleware.common.CommonMiddleware",
    "apps.core.middleware.PublicLanguagePrefixRedirectMiddleware",
    "apps.core.middleware.LegacyRedirectMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.core.attribution_views.AttributionCaptureMiddleware",
    "apps.accounts.middleware.GuestIdentityLockMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "apps.accounts.middleware.OwnerOnlyAdminMiddleware",
    "apps.accounts.middleware.GoogleOnlyAdminLoginMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.core.middleware.SecurityHeadersMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.core.context_processors.site_context",
                "apps.accounts.context_processors.authentication_options",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {"default": env.db("DATABASE_URL")}

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "luxury-smart-apartments",
    }
}

REDIS_URL = env("REDIS_URL", default="").strip()
CACHE_URL = env("CACHE_URL", default="").strip()
if CACHE_URL:
    CACHES["default"] = {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": CACHE_URL,
    }

# Display currencies are converted through SAR. SAR remains the sole payment
# and accounting currency sent to HyperPay.
FX_PROVIDER_URL = env(
    "FX_PROVIDER_URL",
    default="https://open.er-api.com/v6/latest/SAR",
).strip()
FX_PROVIDER_NAME = env("FX_PROVIDER_NAME", default="open.er-api.com").strip()
FX_BASE_CURRENCY = env("FX_BASE_CURRENCY", default="SAR").strip().upper()
FX_SUPPORTED_CURRENCIES = tuple(
    code.strip().upper()
    for code in env.list(
        "FX_SUPPORTED_CURRENCIES",
        default=["SAR", "MAD", "EUR", "USD"],
    )
    if code.strip()
)
FX_CURRENCY_MINOR_UNITS = {"SAR": 2, "MAD": 2, "EUR": 2, "USD": 2}
FX_RATE_CACHE_TTL_SECONDS = env.int("FX_RATE_CACHE_TTL_SECONDS", default=3600)
FX_LKG_MAX_AGE_SECONDS = env.int("FX_LKG_MAX_AGE_SECONDS", default=172800)
FX_REFRESH_LOCK_TTL_SECONDS = env.int("FX_REFRESH_LOCK_TTL_SECONDS", default=15)
FX_REFRESH_LOCK_WAIT_SECONDS = env.float("FX_REFRESH_LOCK_WAIT_SECONDS", default=10.0)
FX_REQUEST_CONNECT_TIMEOUT = env.float("FX_REQUEST_CONNECT_TIMEOUT", default=3.0)
FX_REQUEST_READ_TIMEOUT = env.float("FX_REQUEST_READ_TIMEOUT", default=5.0)
FX_PREFERENCE_COOKIE = "lsa_display_currency"
FX_PREFERENCE_COOKIE_MAX_AGE_SECONDS = 365 * 24 * 60 * 60

parsed_fx_provider_url = urlparse(FX_PROVIDER_URL)
if (
    parsed_fx_provider_url.scheme != "https"
    or not parsed_fx_provider_url.netloc
    or FX_BASE_CURRENCY != "SAR"
    or set(FX_SUPPORTED_CURRENCIES) != {"SAR", "MAD", "EUR", "USD"}
    or FX_RATE_CACHE_TTL_SECONDS <= 0
    or FX_LKG_MAX_AGE_SECONDS <= FX_RATE_CACHE_TTL_SECONDS
    or FX_REFRESH_LOCK_TTL_SECONDS <= 0
    or FX_REFRESH_LOCK_WAIT_SECONDS <= 0
    or FX_REFRESH_LOCK_TTL_SECONDS <= FX_REQUEST_CONNECT_TIMEOUT + FX_REQUEST_READ_TIMEOUT
    or FX_REQUEST_CONNECT_TIMEOUT <= 0
    or FX_REQUEST_READ_TIMEOUT <= 0
    or not FX_PROVIDER_NAME
):
    raise ImproperlyConfigured(
        "FX configuration requires HTTPS, SAR base, and SAR/MAD/EUR/USD support."
    )

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": ("django.contrib.auth.password_validation.UserAttributeSimilarityValidator")},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# Existing guest accounts authenticate by email and password.  django-allauth
# adds Google and Apple as optional identity providers; it does not replace the
# ordinary Django backend that powers the private administration area.
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]
LOGIN_URL = "accounts:login"
# Guest-only additional credential; never opens owner/admin authentication.
# Sending remains closed until the sender's AI/archive exclusion is verified.
ACCOUNT_WHATSAPP_AUTH_ENABLED = env.bool("ACCOUNT_WHATSAPP_AUTH_ENABLED", default=False)
ACCOUNT_WHATSAPP_AUTH_ISOLATED = env.bool("ACCOUNT_WHATSAPP_AUTH_ISOLATED", default=False)
ACCOUNT_WHATSAPP_AUTH_PUBLIC = env.bool("ACCOUNT_WHATSAPP_AUTH_PUBLIC", default=False)
ACCOUNT_WHATSAPP_AUTH_EMAILS = env.list("ACCOUNT_WHATSAPP_AUTH_EMAILS", default=[])
ACCOUNT_WORKGROUP_AUTH_ENABLED = env.bool("ACCOUNT_WORKGROUP_AUTH_ENABLED", default=False)
ACCOUNT_WORKGROUP_AUTH_ONLY_POLICY = env.bool("ACCOUNT_WORKGROUP_AUTH_ONLY_POLICY", default=True)
ACCOUNT_WORKGROUP_AUTH_CUTOVER_AT = env("ACCOUNT_WORKGROUP_AUTH_CUTOVER_AT", default="")
LOYALTY_WORKGROUP_CUTOVER_AT = env("LOYALTY_WORKGROUP_CUTOVER_AT", default="")
LOGIN_REDIRECT_URL = "/ar/"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_UNIQUE_EMAIL = True
# The branded allauth subject templates already name the company. Avoid the
# default technical prefix such as "[luxurysmartapartments.com]".
ACCOUNT_EMAIL_SUBJECT_PREFIX = ""
ACCOUNT_ADAPTER = "apps.accounts.email_adapter.LuxuryAccountAdapter"
SOCIALACCOUNT_ADAPTER = "apps.accounts.social_adapters.LuxurySocialAccountAdapter"
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False
SOCIALACCOUNT_STORE_TOKENS = False

LANGUAGE_CODE = "ar"
LANGUAGES = [
    ("ar", "العربية"),
    ("en", "English"),
    ("fr", "Français"),
]
TIME_ZONE = "Asia/Riyadh"
USE_I18N = True
USE_TZ = True
LOCALE_PATHS = [BASE_DIR / "locale"]
LANGUAGE_COOKIE_SAMESITE = "Lax"

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# The property admin renders every image as an inline row (~13 fields each), so a
# listing with 69 photos submits over 1,000 fields and Django rejects the save with
# TooManyFieldsSent. Raise the cap so image-heavy listings stay editable.
DATA_UPLOAD_MAX_NUMBER_FIELDS = 5000

CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SAMESITE = "Lax"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
X_FRAME_OPTIONS = "DENY"

HOSTAWAY_ACCOUNT_ID = env("HOSTAWAY_ACCOUNT_ID", default="")
HOSTAWAY_API_SECRET = env("HOSTAWAY_API_SECRET", default="")
HOSTAWAY_ACCESS_TOKEN = env("HOSTAWAY_ACCESS_TOKEN", default="")
HOSTAWAY_BASE_URL = env(
    "HOSTAWAY_BASE_URL",
    default="https://api.hostaway.com/v1",
)
HOSTAWAY_CONNECT_TIMEOUT = 5.0
HOSTAWAY_READ_TIMEOUT = 20.0
HOSTAWAY_MAX_GET_ATTEMPTS = 3
# Read by availability browsing only; every binding step bypasses the cache.
HOSTAWAY_CALENDAR_CACHE_TTL = env.int("HOSTAWAY_CALENDAR_CACHE_TTL", default=60)
HOSTAWAY_PRICE_CACHE_TTL = env.int("HOSTAWAY_PRICE_CACHE_TTL", default=60)
HOSTAWAY_LISTING_CURRENCY_CACHE_TTL = env.int("HOSTAWAY_LISTING_CURRENCY_CACHE_TTL", default=300)
HOSTAWAY_TOKEN_CACHE_ALIAS = "default"
HOSTAWAY_TOKEN_CACHE_SAFETY_SECONDS = 300
HOSTAWAY_REQUIRE_SHARED_TOKEN_CACHE = False
HOSTAWAY_IMAGE_CSP_SOURCES = env.list(
    "HOSTAWAY_IMAGE_CSP_SOURCES",
    default=[
        "https://*.amazonaws.com",
        "https://*.hostaway.com",
        "https://a0.muscache.com",
    ],
)
if "https://images.unsplash.com" not in HOSTAWAY_IMAGE_CSP_SOURCES:
    HOSTAWAY_IMAGE_CSP_SOURCES.append("https://images.unsplash.com")

PROPERTY_IMAGE_MAX_BYTES = 10 * 1024 * 1024
PROPERTY_IMAGE_MAX_WIDTH = 12_000
PROPERTY_IMAGE_MAX_HEIGHT = 12_000
PROPERTY_IMAGE_MAX_PIXELS = 50_000_000

AVAILABILITY_RATE_LIMIT_REQUESTS = 20
AVAILABILITY_RATE_LIMIT_WINDOW = 5 * 60


def optional_positive_int(name: str, default: int) -> int:
    """Read a positive integer while treating an empty environment value as unset."""
    raw_value = env(name, default="").strip()
    value = int(raw_value) if raw_value else default
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def strict_bool(name: str, default: bool = False) -> bool:
    """Parse an explicit environment boolean without truthy-string surprises."""
    raw_value = env(name, default="true" if default else "false").strip().casefold()
    if raw_value in {"1", "true", "yes", "on"}:
        return True
    if raw_value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be an explicit boolean value.")


def optional_positive_int_or_none(name: str) -> int | None:
    raw_value = env(name, default="").strip()
    if not raw_value:
        return None
    value = int(raw_value)
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer when configured.")
    return value


BOOKING_QUOTE_TTL_SECONDS = optional_positive_int("BOOKING_QUOTE_TTL_SECONDS", 600)
BOOKING_INTENT_TTL_SECONDS = optional_positive_int("BOOKING_INTENT_TTL_SECONDS", 1800)
BOOKING_INCOMPLETE_RETENTION_DAYS = optional_positive_int("BOOKING_INCOMPLETE_RETENTION_DAYS", 30)
BOOKING_PRICE_TOLERANCE = Decimal("0.00")
BOOKING_INTENT_RATE_LIMIT_REQUESTS = 5
BOOKING_INTENT_RATE_LIMIT_WINDOW = 10 * 60
BOOKING_READ_RATE_LIMIT_REQUESTS = 30
BOOKING_READ_RATE_LIMIT_WINDOW = 5 * 60
BOOKING_MANAGEMENT_ACCESS_RATE_LIMIT_REQUESTS = optional_positive_int(
    "BOOKING_MANAGEMENT_ACCESS_RATE_LIMIT_REQUESTS",
    5,
)
BOOKING_MANAGEMENT_ACCESS_RATE_LIMIT_WINDOW = optional_positive_int(
    "BOOKING_MANAGEMENT_ACCESS_RATE_LIMIT_WINDOW",
    15 * 60,
)
BOOKING_MANAGEMENT_SESSION_TTL_SECONDS = optional_positive_int(
    "BOOKING_MANAGEMENT_SESSION_TTL_SECONDS",
    4 * 60 * 60,
)
BOOKING_MANAGEMENT_ACCESS_LINK_MAX_AGE_SECONDS = optional_positive_int(
    "BOOKING_MANAGEMENT_ACCESS_LINK_MAX_AGE_SECONDS",
    30 * 60,
)

# Draft integration only. No credential is copied from another service or sent to clients.
TELEGRAM_ACTIVATION_ENABLED = strict_bool("TELEGRAM_ACTIVATION_ENABLED")
TELEGRAM_LOYALTY_INVITATIONS_ENABLED = strict_bool("TELEGRAM_LOYALTY_INVITATIONS_ENABLED")
TELEGRAM_STAY_MESSAGES_ENABLED = strict_bool("TELEGRAM_STAY_MESSAGES_ENABLED")
TELEGRAM_STAY_RECEIPTS_ENABLED = strict_bool("TELEGRAM_STAY_RECEIPTS_ENABLED")
TELEGRAM_STAY_CUTOVER_AT = env("TELEGRAM_STAY_CUTOVER_AT", default="").strip()
TELEGRAM_WORKGROUP_HANDOFF_ENABLED = strict_bool("TELEGRAM_WORKGROUP_HANDOFF_ENABLED")
TELEGRAM_WORKGROUP_ONLY_POLICY = True  # Permanent owner policy, independent of sender pause.
TELEGRAM_WORKGROUP_CUTOVER_AT = env("TELEGRAM_WORKGROUP_CUTOVER_AT", default="").strip()
TELEGRAM_APPROVED_REFUND_COPY_REQUEST = env(
    "TELEGRAM_APPROVED_REFUND_COPY_REQUEST", default=""
).strip()

# Local, cardless payment simulation for development and acceptance testing only.
# DEBUG is deliberately part of the guard so this can never be enabled in production
# by a stale environment variable.
PAYMENT_SANDBOX_ENABLED = DEBUG and strict_bool("PAYMENT_SANDBOX_ENABLED")

# HyperPay TEST and production are separate, explicit configurations. Credentials
# are never shared between them and the base URL is pinned for each environment.
HYPERPAY_ENABLED = strict_bool("HYPERPAY_ENABLED")
# Rollout is explicit. Neither deploying code nor visiting a link enables collection.
RESERVATION_PAYMENT_LINKS_ENABLED = strict_bool("RESERVATION_PAYMENT_LINKS_ENABLED")
BOOKING_VCC_COLLECTION_ENABLED = strict_bool("BOOKING_VCC_COLLECTION_ENABLED")
# Non-secret evidence reference; only explicit reviewed merchant acceptance enables debit.
BOOKING_VCC_APPROVAL_REFERENCE = env("BOOKING_VCC_APPROVAL_REFERENCE", default="").strip()
BOOKING_VCC_APPROVED_ENTITY_FINGERPRINT = env(
    "BOOKING_VCC_APPROVED_ENTITY_FINGERPRINT", default=""
).strip()
BOOKING_VCC_APPROVED_ENVIRONMENT = env("BOOKING_VCC_APPROVED_ENVIRONMENT", default="").strip()
MANUAL_PAYMENT_RECEIPTS_ENABLED = strict_bool("MANUAL_PAYMENT_RECEIPTS_ENABLED")
RESERVATION_PAYMENT_LINK_TTL_SECONDS = optional_positive_int(
    "RESERVATION_PAYMENT_LINK_TTL_SECONDS", 86400
)
HYPERPAY_ENVIRONMENT = env("HYPERPAY_ENVIRONMENT", default="test").strip().lower()
# Do not advertise Apple Pay on the live checkout until production onboarding
# has been verified. This opt-in does not disable the separate TEST/UAT flow.
HYPERPAY_APPLE_PAY_PRODUCTION_ENABLED = strict_bool("HYPERPAY_APPLE_PAY_PRODUCTION_ENABLED")
# Public Apple Merchant ID, not the HyperPay entity or an access credential.
HYPERPAY_APPLE_PAY_MERCHANT_IDENTIFIER = env(
    "HYPERPAY_APPLE_PAY_MERCHANT_IDENTIFIER",
    default="merchant.com.luxurysmartapartments",
).strip()
HYPERPAY_BASE_URL = env(
    "HYPERPAY_BASE_URL",
    default="https://eu-test.oppwa.com/",
).strip()
HYPERPAY_ENTITY_ID = env("HYPERPAY_ENTITY_ID", default="").strip()
HYPERPAY_ACCESS_TOKEN = env("HYPERPAY_ACCESS_TOKEN", default="").strip()
HYPERPAY_CURRENCY = env("HYPERPAY_CURRENCY", default="SAR").strip().upper()
HYPERPAY_PAYMENT_TYPE = env("HYPERPAY_PAYMENT_TYPE", default="DB").strip().upper()
HYPERPAY_PREPAYMENT_REVALIDATION_ENABLED = strict_bool(
    "HYPERPAY_PREPAYMENT_REVALIDATION_ENABLED",
    True,
)
# Refunds are deliberately a separate opt-in from collecting a payment. The
# production guard prevents an otherwise harmless deployment from returning
# real money before the sandbox flow has been accepted.
HYPERPAY_REFUNDS_ENABLED = strict_bool("HYPERPAY_REFUNDS_ENABLED")
HYPERPAY_REFUNDS_PRODUCTION_ENABLED = strict_bool("HYPERPAY_REFUNDS_PRODUCTION_ENABLED")
HYPERPAY_RETURN_TOKEN_MAX_AGE_SECONDS = env.int(
    "HYPERPAY_RETURN_TOKEN_MAX_AGE_SECONDS", default=86400
)
HYPERPAY_CONNECT_TIMEOUT = 5.0
HYPERPAY_READ_TIMEOUT = 20.0
HYPERPAY_ALLOWED_BRANDS = ("MADA", "VISA", "MASTER")
if HYPERPAY_ENVIRONMENT == "test" or (
    HYPERPAY_ENVIRONMENT == "production" and HYPERPAY_APPLE_PAY_PRODUCTION_ENABLED
):
    HYPERPAY_ALLOWED_BRANDS += ("APPLEPAY",)
# This public verification file is supplied by Apple for the exact merchant
# domain. It contains no private key and must be served without byte changes.
APPLE_PAY_DOMAIN_ASSOCIATION_FILE = env(
    "APPLE_PAY_DOMAIN_ASSOCIATION_FILE",
    default="/etc/secrets/apple_pay_domain_association",
).strip()
HYPERPAY_APPROVED_BASE_URLS = {
    "test": "https://eu-test.oppwa.com/",
    "production": "https://eu-prod.oppwa.com/",
}
HYPERPAY_WIDGET_ORIGIN = HYPERPAY_BASE_URL.rstrip("/")
if HYPERPAY_ENABLED:
    parsed_hyperpay_url = urlparse(HYPERPAY_BASE_URL)
    if (
        HYPERPAY_ENVIRONMENT not in HYPERPAY_APPROVED_BASE_URLS
        or HYPERPAY_BASE_URL != HYPERPAY_APPROVED_BASE_URLS.get(HYPERPAY_ENVIRONMENT)
        or parsed_hyperpay_url.scheme != "https"
        or HYPERPAY_CURRENCY != "SAR"
        or HYPERPAY_PAYMENT_TYPE != "DB"
    ):
        raise ImproperlyConfigured(
            "HyperPay requires an approved TEST or production host with SAR/DB."
        )
    if not HYPERPAY_ENTITY_ID or not HYPERPAY_ACCESS_TOKEN:
        raise ImproperlyConfigured(
            "HYPERPAY_ENTITY_ID and HYPERPAY_ACCESS_TOKEN are required when HyperPay is enabled."
        )

HOSTAWAY_LIVE_BOOKING_ENABLED = strict_bool("HOSTAWAY_LIVE_BOOKING_ENABLED")
HOSTAWAY_QUICK_CLASSIFICATION_WRITE_ENABLED = strict_bool(
    "HOSTAWAY_QUICK_CLASSIFICATION_WRITE_ENABLED"
)
HOSTAWAY_WEBHOOK_RECEIVER_ENABLED = strict_bool("HOSTAWAY_WEBHOOK_RECEIVER_ENABLED")
HOSTAWAY_WEBHOOK_PROCESSING_ENABLED = strict_bool("HOSTAWAY_WEBHOOK_PROCESSING_ENABLED")
HOSTAWAY_WEBHOOK_BASIC_AUTH_USERNAME = env(
    "HOSTAWAY_WEBHOOK_BASIC_AUTH_USERNAME",
    default="",
)
HOSTAWAY_WEBHOOK_BASIC_AUTH_PASSWORD = env(
    "HOSTAWAY_WEBHOOK_BASIC_AUTH_PASSWORD",
    default="",
)
HOSTAWAY_WEBHOOK_MAX_BODY_BYTES = optional_positive_int(
    "HOSTAWAY_WEBHOOK_MAX_BODY_BYTES",
    262_144,
)
HOSTAWAY_WEBHOOK_ALLOWED_EVENTS = tuple(
    value.strip()
    for value in env.list(
        "HOSTAWAY_WEBHOOK_ALLOWED_EVENTS",
        default=["reservation.created", "reservation.updated"],
    )
    if value.strip()
)
HOSTAWAY_RESERVATION_PROVIDER = env(
    "HOSTAWAY_RESERVATION_PROVIDER",
    default="LuxurySmartApartments",
).strip()
HOSTAWAY_DIRECT_CHANNEL_ID = optional_positive_int_or_none("HOSTAWAY_DIRECT_CHANNEL_ID")
HOSTAWAY_RESERVATION_REQUEST_TIMEOUT_SECONDS = optional_positive_int(
    "HOSTAWAY_RESERVATION_REQUEST_TIMEOUT_SECONDS",
    20,
)
HOSTAWAY_LIVE_MODIFICATION_ENABLED = strict_bool("HOSTAWAY_LIVE_MODIFICATION_ENABLED")
HOSTAWAY_LIVE_EXTENSION_ENABLED = strict_bool("HOSTAWAY_LIVE_EXTENSION_ENABLED")
HOSTAWAY_LIVE_CANCELLATION_ENABLED = strict_bool("HOSTAWAY_LIVE_CANCELLATION_ENABLED")
BOOKING_MODIFICATION_REQUEST_TTL_SECONDS = optional_positive_int(
    "BOOKING_MODIFICATION_REQUEST_TTL_SECONDS",
    1800,
)
BOOKING_EXTENSION_MAX_NIGHTS = optional_positive_int("BOOKING_EXTENSION_MAX_NIGHTS", 30)
BOOKING_MODIFICATION_CUTOFF_HOURS = optional_positive_int(
    "BOOKING_MODIFICATION_CUTOFF_HOURS",
    48,
)
BOOKING_CANCELLATION_REQUEST_ENABLED = strict_bool(
    "BOOKING_CANCELLATION_REQUEST_ENABLED",
    True,
)
BOOKING_AUTOMATIC_MODIFICATION_APPROVAL = strict_bool("BOOKING_AUTOMATIC_MODIFICATION_APPROVAL")
BOOKING_AUTOMATIC_CANCELLATION_ENABLED = strict_bool("BOOKING_AUTOMATIC_CANCELLATION_ENABLED")
# A cancellation can create a refund obligation without sending money.  This is
# an additional, production-only opt-in for returning an eligible cancellation
# refund to the original HyperPay payment method automatically.
BOOKING_AUTOMATIC_REFUND_ENABLED = strict_bool("BOOKING_AUTOMATIC_REFUND_ENABLED")
# Launch policy: every direct website booking can be cancelled in full up to
# the listed check-in time. A later phase may switch this off and use the
# per-property refund tiers again without changing the guest workflow.
BOOKING_LAUNCH_FLEXIBLE_CANCELLATION_ENABLED = strict_bool(
    "BOOKING_LAUNCH_FLEXIBLE_CANCELLATION_ENABLED"
)
# Working days the guest is told a bank transfer takes. Shown wherever a
# refund is promised, so the promise is changed in one place.
BOOKING_REFUND_WORKING_DAYS = optional_positive_int("BOOKING_REFUND_WORKING_DAYS", 5)
BOOKING_MODIFICATION_RATE_LIMIT_REQUESTS = 10
BOOKING_MODIFICATION_RATE_LIMIT_WINDOW = 10 * 60
HOSTAWAY_WEBHOOK_RATE_LIMIT_REQUESTS = 120
HOSTAWAY_WEBHOOK_RATE_LIMIT_WINDOW = 60
HOSTAWAY_WEBHOOK_MAX_PROCESSING_ATTEMPTS = 5

HOSTAWAY_AUTO_SYNC_ENABLED = strict_bool("HOSTAWAY_AUTO_SYNC_ENABLED")
HOSTAWAY_AUTO_SYNC_INTERVAL_MINUTES = optional_positive_int(
    "HOSTAWAY_AUTO_SYNC_INTERVAL_MINUTES",
    5,
)
# Trustindex is the only public review authority. The legacy Hostaway review
# importer remains available for audit/history but is disabled by default and
# must never run from the automatic property-sync schedule.
HOSTAWAY_REVIEW_SYNC_ENABLED = strict_bool("HOSTAWAY_REVIEW_SYNC_ENABLED")
TRUSTINDEX_REVIEW_SYNC_ENABLED = strict_bool("TRUSTINDEX_REVIEW_SYNC_ENABLED")
TRUSTINDEX_REVIEW_SYNC_INTERVAL_MINUTES = optional_positive_int(
    "TRUSTINDEX_REVIEW_SYNC_INTERVAL_MINUTES",
    1440,
)
# Independent jobs: property descriptions, images and amenities are website-owned.
HOSTAWAY_PRICE_CALENDAR_SYNC_ENABLED = strict_bool("HOSTAWAY_PRICE_CALENDAR_SYNC_ENABLED")
HOSTAWAY_PRICE_CALENDAR_SYNC_HOUR = env.int("HOSTAWAY_PRICE_CALENDAR_SYNC_HOUR", default=16)
HOSTAWAY_PRICE_CALENDAR_SYNC_MINUTE = env.int("HOSTAWAY_PRICE_CALENDAR_SYNC_MINUTE", default=30)
HOSTAWAY_WEBSITE_RESERVATION_SYNC_ENABLED = strict_bool("HOSTAWAY_WEBSITE_RESERVATION_SYNC_ENABLED")
HOSTAWAY_FINANCIAL_RECEIPTS_ENABLED = strict_bool("HOSTAWAY_FINANCIAL_RECEIPTS_ENABLED")
HOSTAWAY_FINANCIAL_RECEIPTS_START_AT = env("HOSTAWAY_FINANCIAL_RECEIPTS_START_AT", default="")
if not 0 <= HOSTAWAY_PRICE_CALENDAR_SYNC_HOUR <= 23 or not (
    0 <= HOSTAWAY_PRICE_CALENDAR_SYNC_MINUTE <= 59
):
    raise ImproperlyConfigured("Invalid daily calendar sync time.")
HOSTAWAY_WEBHOOK_PROCESS_INTERVAL_MINUTES = optional_positive_int(
    "HOSTAWAY_WEBHOOK_PROCESS_INTERVAL_MINUTES",
    1,
)
HOSTAWAY_BOOKING_RECONCILIATION_INTERVAL_MINUTES = optional_positive_int(
    "HOSTAWAY_BOOKING_RECONCILIATION_INTERVAL_MINUTES",
    1,
)
BOOKING_EXPIRATION_INTERVAL_MINUTES = optional_positive_int(
    "BOOKING_EXPIRATION_INTERVAL_MINUTES",
    5,
)
HOSTAWAY_AUTO_PUBLISH_NEW_LISTINGS = strict_bool(
    "HOSTAWAY_AUTO_PUBLISH_NEW_LISTINGS",
    True,
)
HOSTAWAY_AUTO_PUBLISH_REQUIRE_ACTIVE = strict_bool(
    "HOSTAWAY_AUTO_PUBLISH_REQUIRE_ACTIVE",
    True,
)
HOSTAWAY_AUTO_PUBLISH_REQUIRE_IMAGE = strict_bool(
    "HOSTAWAY_AUTO_PUBLISH_REQUIRE_IMAGE",
    True,
)
HOSTAWAY_AUTO_PUBLISH_REQUIRE_CAPACITY = strict_bool(
    "HOSTAWAY_AUTO_PUBLISH_REQUIRE_CAPACITY",
    True,
)
HOSTAWAY_AUTO_PUBLISH_REQUIRE_CURRENCY = strict_bool(
    "HOSTAWAY_AUTO_PUBLISH_REQUIRE_CURRENCY",
    True,
)
HOSTAWAY_AUTO_PUBLISH_REQUIRE_CITY = strict_bool(
    "HOSTAWAY_AUTO_PUBLISH_REQUIRE_CITY",
)
CELERY_SYNC_DISPATCH_ENABLED = strict_bool("CELERY_SYNC_DISPATCH_ENABLED")

CELERY_BROKER_URL = REDIS_URL or "redis://127.0.0.1:6379/0"
CELERY_RESULT_BACKEND = REDIS_URL or None
CELERY_TASK_IGNORE_RESULT = CELERY_RESULT_BACKEND is None
CELERY_TASK_TIME_LIMIT = 10 * 60
CELERY_TASK_SOFT_TIME_LIMIT = 9 * 60
# Beat interprets every crontab below in Riyadh civil time. Keeping this
# explicit protects the documented 08:00 operations summary from a Celery or
# environment default silently shifting it back to UTC.
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True

SITE_CANONICAL_URL = env("SITE_CANONICAL_URL", default="http://localhost:8000").rstrip("/")
CONTACT_RATE_LIMIT_REQUESTS = 5
CONTACT_RATE_LIMIT_WINDOW = 10 * 60
CONTACT_AI_PROVIDER = env("CONTACT_AI_PROVIDER", default="sma").strip()
CONTACT_GEMINI_API_KEY = env("CONTACT_GEMINI_API_KEY", default="").strip()
CONTACT_GEMINI_MODEL = env("CONTACT_GEMINI_MODEL", default="gemini-3.5-flash-lite").strip()
CONTACT_TURNSTILE_ENABLED = strict_bool("CONTACT_TURNSTILE_ENABLED")
CONTACT_TURNSTILE_SITE_KEY = env("CONTACT_TURNSTILE_SITE_KEY", default="").strip()
CONTACT_TURNSTILE_SECRET_KEY = env("CONTACT_TURNSTILE_SECRET_KEY", default="").strip()
CONTACT_TURNSTILE_ALLOWED_HOSTNAMES = env.list(
    "CONTACT_TURNSTILE_ALLOWED_HOSTNAMES",
    default=["luxurysmartapartments.com", "www.luxurysmartapartments.com"],
)

EMAIL_DELIVERY_ENABLED = strict_bool("EMAIL_DELIVERY_ENABLED")
EMAIL_BACKEND = env(
    "EMAIL_BACKEND",
    default="django.core.mail.backends.console.EmailBackend",
).strip()
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="").strip()
EMAIL_REPLY_TO = env("EMAIL_REPLY_TO", default="").strip()
SUPPORT_EMAIL = env("SUPPORT_EMAIL", default="").strip()
OPERATIONS_EMAIL = env("OPERATIONS_EMAIL", default="").strip()
EMAIL_HOST = env("EMAIL_HOST", default="").strip()
EMAIL_PORT = optional_positive_int("EMAIL_PORT", 587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="").strip()
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = strict_bool("EMAIL_USE_TLS", True)
EMAIL_USE_SSL = strict_bool("EMAIL_USE_SSL")
EMAIL_TIMEOUT = optional_positive_int("EMAIL_TIMEOUT_SECONDS", 15)
EMAIL_MAX_RETRIES = optional_positive_int("EMAIL_MAX_RETRIES", 3)
EMAIL_RETRY_DELAY_SECONDS = optional_positive_int("EMAIL_RETRY_DELAY_SECONDS", 60)
EMAIL_BRAND_NAME = env(
    "EMAIL_BRAND_NAME",
    default="Luxury Smart Apartments",
).strip()
SITE_BASE_URL = env("SITE_BASE_URL", default=SITE_CANONICAL_URL).rstrip("/")
EMAIL_LOGO_URL = env("EMAIL_LOGO_URL", default="").strip()
EMAIL_CONTACT_PHONE = env("EMAIL_CONTACT_PHONE", default="").strip()
ACCOUNT_EMAIL_VERIFICATION_CODE_MAX_AGE_SECONDS = optional_positive_int(
    "ACCOUNT_EMAIL_VERIFICATION_CODE_MAX_AGE_SECONDS", 15 * 60
)

# Fallback used by the floating WhatsApp button when SiteSetting has no number.
WHATSAPP_CONTACT_NUMBER = env("WHATSAPP_CONTACT_NUMBER", default="+966501205651").strip()
WHATSAPP_DEFAULT_COUNTRY_CODE = env("WHATSAPP_DEFAULT_COUNTRY_CODE", default="966").strip()
# Private operations recipient for a reviewed manual-payment-link request.
# Kept separate from the public guest-support WhatsApp number.
ACCOUNTING_WHATSAPP_NAME = env("ACCOUNTING_WHATSAPP_NAME", default="").strip()
ACCOUNTING_WHATSAPP_NUMBER = env("ACCOUNTING_WHATSAPP_NUMBER", default="").strip()
# UltraMsg is used only for the private accounting alert that follows a
# confirmed owner-created Hostaway booking.  It is deliberately off until the
# deployment has the instance credentials; the public WhatsApp support button
# never uses these values.
ULTRAMSG_ENABLED = strict_bool("ULTRAMSG_ENABLED")
ULTRAMSG_API_BASE_URL = env("ULTRAMSG_API_BASE_URL", default="https://api.ultramsg.com").rstrip("/")
ULTRAMSG_INSTANCE_ID = env("ULTRAMSG_INSTANCE_ID", default="").strip()
ULTRAMSG_TOKEN = env("ULTRAMSG_TOKEN", default="").strip()
ULTRAMSG_CONNECT_TIMEOUT = 5.0
ULTRAMSG_READ_TIMEOUT = 20.0
if ULTRAMSG_ENABLED:
    parsed_ultramsg_url = urlparse(ULTRAMSG_API_BASE_URL)
    if (
        parsed_ultramsg_url.scheme != "https"
        or parsed_ultramsg_url.hostname != "api.ultramsg.com"
        or not ULTRAMSG_INSTANCE_ID
        or not ULTRAMSG_TOKEN
        or not ACCOUNTING_WHATSAPP_NUMBER
    ):
        raise ImproperlyConfigured(
            "UltraMsg needs its approved HTTPS API URL, instance ID, token, and accounting number."
        )

NOTIFICATIONS_ENABLED = strict_bool("NOTIFICATIONS_ENABLED", True)
ADMIN_NOTIFICATION_EMAIL_ENABLED = strict_bool("ADMIN_NOTIFICATION_EMAIL_ENABLED")
CONTACT_NOTIFICATION_EMAIL_ENABLED = strict_bool("CONTACT_NOTIFICATION_EMAIL_ENABLED")
BOOKING_NOTIFICATION_EMAIL_ENABLED = strict_bool("BOOKING_NOTIFICATION_EMAIL_ENABLED")
MODIFICATION_NOTIFICATION_EMAIL_ENABLED = strict_bool(
    "MODIFICATION_NOTIFICATION_EMAIL_ENABLED",
)
EMAIL_TASK_SCHEDULE_ENABLED = strict_bool("EMAIL_TASK_SCHEDULE_ENABLED")

CONTACT_MESSAGE_RETENTION_DAYS = optional_positive_int(
    "CONTACT_MESSAGE_RETENTION_DAYS",
    365,
)
EMAIL_DELIVERY_RETENTION_DAYS = optional_positive_int(
    "EMAIL_DELIVERY_RETENTION_DAYS",
    180,
)
NOTIFICATION_RETENTION_DAYS = optional_positive_int(
    "NOTIFICATION_RETENTION_DAYS",
    180,
)
AUDIT_LOG_RETENTION_DAYS = optional_positive_int("AUDIT_LOG_RETENTION_DAYS", 730)

# There is one operational owner.  A social provider can verify an identity,
# but it cannot grant operational authority: the exact email and Django's
# administrative flags are both required by apps.accounts.access.
OPERATIONS_OWNER_EMAIL = (
    env(
        "OPERATIONS_OWNER_EMAIL",
        default="saeed@luxurysmartapartments.com",
    )
    .strip()
    .casefold()
)
if "@" not in OPERATIONS_OWNER_EMAIL:
    raise ImproperlyConfigured("OPERATIONS_OWNER_EMAIL must be a valid business email address.")
OPERATIONS_OWNER_ENFORCEMENT_ENABLED = strict_bool(
    "OPERATIONS_OWNER_ENFORCEMENT_ENABLED",
    True,
)

# OAuth secrets live only in the deployment environment.  They are never
# stored in Django's database or committed to Git.  The buttons remain hidden
# until their provider has been deliberately enabled and fully configured.
GOOGLE_SIGN_IN_ENABLED = strict_bool("GOOGLE_SIGN_IN_ENABLED")
OWNER_SUPABASE_READER_ENABLED = strict_bool("OWNER_SUPABASE_READER_ENABLED")
OWNER_SUPABASE_READER_CATALOG = env("OWNER_SUPABASE_READER_CATALOG", default="")
OWNER_SUPABASE_READER_PROJECTS = env("OWNER_SUPABASE_READER_PROJECTS", default="")
OWNER_SUPABASE_READER_MANAGEMENT_TOKEN = env("OWNER_SUPABASE_READER_MANAGEMENT_TOKEN", default="")
GOOGLE_OAUTH_CLIENT_ID = env("GOOGLE_OAUTH_CLIENT_ID", default="").strip()
GOOGLE_OAUTH_CLIENT_SECRET = env("GOOGLE_OAUTH_CLIENT_SECRET", default="").strip()
APPLE_SIGN_IN_ENABLED = strict_bool("APPLE_SIGN_IN_ENABLED")
APPLE_SERVICE_ID = env("APPLE_SERVICE_ID", default="").strip()
APPLE_KEY_ID = env("APPLE_KEY_ID", default="").strip()
APPLE_TEAM_ID = env("APPLE_TEAM_ID", default="").strip()
APPLE_PRIVATE_KEY = env("APPLE_PRIVATE_KEY", default="").replace("\\n", "\n").strip()

SOCIALACCOUNT_PROVIDERS: dict[str, dict] = {}
# The private owner sign-in begins from a normal navigation link rather than a
# form POST. Some mobile browsers and embedded web views suppress the latter
# on Django's admin login screen. allauth still protects the OAuth return flow
# with its state and PKCE checks, while the account adapter grants staff access
# only to the verified operations-owner email.
SOCIALACCOUNT_LOGIN_ON_GET = GOOGLE_SIGN_IN_ENABLED
if GOOGLE_SIGN_IN_ENABLED:
    if not GOOGLE_OAUTH_CLIENT_ID or not GOOGLE_OAUTH_CLIENT_SECRET:
        raise ImproperlyConfigured(
            "GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET are required "
            "when GOOGLE_SIGN_IN_ENABLED is true."
        )
    SOCIALACCOUNT_PROVIDERS["google"] = {
        "APP": {
            "client_id": GOOGLE_OAUTH_CLIENT_ID,
            "secret": GOOGLE_OAUTH_CLIENT_SECRET,
            "key": "",
        },
        "SCOPE": ["openid", "profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
        "OAUTH_PKCE_ENABLED": True,
        "VERIFIED_EMAIL": True,
    }
if APPLE_SIGN_IN_ENABLED:
    if not all((APPLE_SERVICE_ID, APPLE_KEY_ID, APPLE_TEAM_ID, APPLE_PRIVATE_KEY)):
        raise ImproperlyConfigured(
            "Apple sign-in requires APPLE_SERVICE_ID, APPLE_KEY_ID, APPLE_TEAM_ID, "
            "and APPLE_PRIVATE_KEY."
        )
    SOCIALACCOUNT_PROVIDERS["apple"] = {
        "APPS": [
            {
                "client_id": APPLE_SERVICE_ID,
                "secret": APPLE_KEY_ID,
                "key": APPLE_TEAM_ID,
                "settings": {"certificate_key": APPLE_PRIVATE_KEY},
            }
        ],
        "VERIFIED_EMAIL": True,
    }

GOOGLE_INTEGRATIONS_ENABLED = strict_bool("GOOGLE_INTEGRATIONS_ENABLED")
# Server-only Google Routes credential, independent of analytics and sign-in.
GOOGLE_ROUTES_ENABLED = strict_bool("GOOGLE_ROUTES_ENABLED")
GOOGLE_ROUTES_API_KEY = env("GOOGLE_ROUTES_API_KEY", default="").strip()
GOOGLE_ROUTES_DAILY_LIMIT = optional_positive_int("GOOGLE_ROUTES_DAILY_LIMIT", 150)
GOOGLE_ROUTES_REQUIRE_SHARED_CACHE = strict_bool("GOOGLE_ROUTES_REQUIRE_SHARED_CACHE", True)
# Optional checkout address suggestions. Server-only key; no browser SDK.
GOOGLE_PLACES_ENABLED = strict_bool("GOOGLE_PLACES_ENABLED")
GOOGLE_PLACES_API_KEY = env("GOOGLE_PLACES_API_KEY", default="").strip() or GOOGLE_ROUTES_API_KEY
GOOGLE_PLACES_DAILY_LIMIT = optional_positive_int("GOOGLE_PLACES_DAILY_LIMIT", 300)
GOOGLE_PLACES_REQUIRE_SHARED_CACHE = strict_bool("GOOGLE_PLACES_REQUIRE_SHARED_CACHE", True)
# Public, HTTP-referrer-restricted browser key. Never fall back to server keys.
GOOGLE_NEARBY_ENABLED = strict_bool("GOOGLE_NEARBY_ENABLED")
GOOGLE_MAPS_BROWSER_API_KEY = env("GOOGLE_MAPS_BROWSER_API_KEY", default="").strip()
GOOGLE_NEARBY_MAP_ID = env("GOOGLE_NEARBY_MAP_ID", default="DEMO_MAP_ID").strip() or "DEMO_MAP_ID"
GOOGLE_TAG_MANAGER_ENABLED = strict_bool("GOOGLE_TAG_MANAGER_ENABLED")
GOOGLE_TAG_GATEWAY_ENABLED = strict_bool("GOOGLE_TAG_GATEWAY_ENABLED")
GOOGLE_TAG_MANAGER_CONTAINER_ID = env(
    "GOOGLE_TAG_MANAGER_CONTAINER_ID",
    default="",
).strip()
GOOGLE_ANALYTICS_ENABLED = strict_bool("GOOGLE_ANALYTICS_ENABLED")
GOOGLE_ANALYTICS_MEASUREMENT_ID = env(
    "GOOGLE_ANALYTICS_MEASUREMENT_ID",
    default="",
).strip()
GOOGLE_ANALYTICS_DEBUG_MODE = strict_bool("GOOGLE_ANALYTICS_DEBUG_MODE")
GOOGLE_ADS_ENABLED = strict_bool("GOOGLE_ADS_ENABLED")
GOOGLE_ADS_CONVERSION_ID = env("GOOGLE_ADS_CONVERSION_ID", default="").strip()
GOOGLE_ADS_BOOKING_CONVERSION_LABEL = env(
    "GOOGLE_ADS_BOOKING_CONVERSION_LABEL",
    default="",
).strip()
GOOGLE_ADS_CONTACT_CONVERSION_LABEL = env(
    "GOOGLE_ADS_CONTACT_CONVERSION_LABEL",
    default="",
).strip()
GOOGLE_ADS_ENHANCED_CONVERSIONS_ENABLED = strict_bool("GOOGLE_ADS_ENHANCED_CONVERSIONS_ENABLED")
GOOGLE_SITE_VERIFICATION = env("GOOGLE_SITE_VERIFICATION", default="").strip()
GOOGLE_SEARCH_CONSOLE_ENABLED = strict_bool("GOOGLE_SEARCH_CONSOLE_ENABLED")
GOOGLE_CONSENT_MODE_ENABLED = strict_bool("GOOGLE_CONSENT_MODE_ENABLED", True)
GOOGLE_CONSENT_DEFAULT_ANALYTICS_STORAGE = env(
    "GOOGLE_CONSENT_DEFAULT_ANALYTICS_STORAGE",
    default="denied",
).strip()
GOOGLE_CONSENT_DEFAULT_AD_STORAGE = env(
    "GOOGLE_CONSENT_DEFAULT_AD_STORAGE",
    default="denied",
).strip()
GOOGLE_CONSENT_DEFAULT_AD_USER_DATA = env(
    "GOOGLE_CONSENT_DEFAULT_AD_USER_DATA",
    default="denied",
).strip()
GOOGLE_CONSENT_DEFAULT_AD_PERSONALIZATION = env(
    "GOOGLE_CONSENT_DEFAULT_AD_PERSONALIZATION",
    default="denied",
).strip()
COOKIE_CONSENT_ENABLED = strict_bool("COOKIE_CONSENT_ENABLED", True)
COOKIE_CONSENT_VERSION = optional_positive_int("COOKIE_CONSENT_VERSION", 1)
COOKIE_CONSENT_MAX_AGE_DAYS = optional_positive_int(
    "COOKIE_CONSENT_MAX_AGE_DAYS",
    180,
)
ANALYTICS_EVENT_DEBUG_ENABLED = strict_bool("ANALYTICS_EVENT_DEBUG_ENABLED")
SITEMAP_CACHE_SECONDS = 300

MESSAGE_SOURCE_AUTH_ENABLED = strict_bool("MESSAGE_SOURCE_AUTH_ENABLED")
MESSAGE_SOURCE_V2_ENABLED = strict_bool("MESSAGE_SOURCE_V2_ENABLED")
MESSAGE_PAYMENT_REQUEST_SOURCE_V2_ENABLED = strict_bool("MESSAGE_PAYMENT_REQUEST_SOURCE_V2_ENABLED")
# Compatibility starts closed; only newly captured journals after a coordinated
# future cutover can carry the new profile. Existing logical IDs are never adopted.
MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED = strict_bool("MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED")
MESSAGE_SHARED_WEBSITE_ATTEMPTS_CUTOVER_AT = env(
    "MESSAGE_SHARED_WEBSITE_ATTEMPTS_CUTOVER_AT", default=""
).strip()
MESSAGE_PAYMENT_REQUEST_SOURCE_CUTOVER_AT = env(
    "MESSAGE_PAYMENT_REQUEST_SOURCE_CUTOVER_AT", default=""
).strip()
MESSAGE_LOYALTY_SOURCE_V2_ENABLED = strict_bool("MESSAGE_LOYALTY_SOURCE_V2_ENABLED")
MESSAGE_LOYALTY_SOURCE_CUTOVER_AT = env("MESSAGE_LOYALTY_SOURCE_CUTOVER_AT", default="").strip()
MESSAGE_CANCELLATION_SOURCE_V2_ENABLED = strict_bool("MESSAGE_CANCELLATION_SOURCE_V2_ENABLED")
MESSAGE_CANCELLATION_SOURCE_CUTOVER_AT = env(
    "MESSAGE_CANCELLATION_SOURCE_CUTOVER_AT", default=""
).strip()
MESSAGE_EXTENSION_SOURCE_V2_ENABLED = strict_bool("MESSAGE_EXTENSION_SOURCE_V2_ENABLED")
MESSAGE_EXTENSION_SOURCE_CUTOVER_AT = env("MESSAGE_EXTENSION_SOURCE_CUTOVER_AT", default="").strip()
MESSAGE_REVIEW_SOURCE_V2_ENABLED = strict_bool("MESSAGE_REVIEW_SOURCE_V2_ENABLED")
MESSAGE_REVIEW_SOURCE_CUTOVER_AT = env("MESSAGE_REVIEW_SOURCE_CUTOVER_AT", default="").strip()
MESSAGE_SOURCE_RELAY_ENABLED = strict_bool("MESSAGE_SOURCE_RELAY_ENABLED")
MESSAGE_SOURCE_CUTOVER_AT = env("MESSAGE_SOURCE_CUTOVER_AT", default="").strip()
MESSAGE_RECEIPTS_ENABLED = strict_bool("MESSAGE_RECEIPTS_ENABLED")
WEBSITE_GUEST_MESSAGE_TRANSPORT = env("WEBSITE_GUEST_MESSAGE_TRANSPORT", default="ultramsg").strip()
if WEBSITE_GUEST_MESSAGE_TRANSPORT not in {"ultramsg", "ycloud_central"}:
    raise ImproperlyConfigured("Unsupported website guest-message transport.")

MORNING07_N8N_ENABLED = strict_bool("MORNING07_N8N_ENABLED")
MORNING07_UNIFIED_SOURCE_ENABLED = strict_bool("MORNING07_UNIFIED_SOURCE_ENABLED")
MORNING07_N8N_WEBHOOK_URL = env("MORNING07_N8N_WEBHOOK_URL", default="").strip()
MORNING07_PAYMENT_HANDOFF_ENABLED = strict_bool("MORNING07_PAYMENT_HANDOFF_ENABLED")
MORNING07_PAYMENT_WEBHOOK_URL = env("MORNING07_PAYMENT_WEBHOOK_URL", default="").strip()
if MORNING07_PAYMENT_HANDOFF_ENABLED and (
    not MORNING07_N8N_ENABLED
    or MORNING07_PAYMENT_WEBHOOK_URL
    != "https://lsa25.app.n8n.cloud/webhook/lsa07-morning-payment-v1"
):
    raise ImproperlyConfigured(
        "Morning07 payment handoff requires its dedicated webhook and booking integration."
    )
MORNING07_WORK_GROUP_ID = "120363408128237629@g.us"
if (
    MORNING07_N8N_ENABLED
    and MORNING07_N8N_WEBHOOK_URL != "https://lsa25.app.n8n.cloud/webhook/lsa07-morning-stay-v1"
):
    raise ImproperlyConfigured("Scenario 07 requires its dedicated n8n webhook URL.")

# Independent admin-only daytime journey; deploy disabled until both sides are ready.
DAY_USE08_ENABLED = strict_bool("DAY_USE08_ENABLED")
DAY_USE08_WEBHOOK_URL = env("DAY_USE08_WEBHOOK_URL", default="").strip()
DAY_USE08_PAYMENT_WEBHOOK_URL = env("DAY_USE08_PAYMENT_WEBHOOK_URL", default="").strip()
DAY_USE08_OWNERSHIP_WEBHOOK_URL = env("DAY_USE08_OWNERSHIP_WEBHOOK_URL", default="").strip()
DAY_USE08_WORK_GROUP_ID = MORNING07_WORK_GROUP_ID
if DAY_USE08_ENABLED:
    for actual, suffix in (
        (DAY_USE08_WEBHOOK_URL, "booking"),
        (DAY_USE08_PAYMENT_WEBHOOK_URL, "payment"),
        (DAY_USE08_OWNERSHIP_WEBHOOK_URL, "ownership"),
    ):
        if actual != f"https://lsa25.app.n8n.cloud/webhook/lsa08-day-use-{suffix}-v1":
            raise ImproperlyConfigured("Scenario 08 requires its dedicated webhook URLs.")

ADS_PAID_SOURCE_SYNC_ENABLED = strict_bool("ADS_PAID_SOURCE_SYNC_ENABLED")
ADS_PAID_SOURCE_EXPORT_ENABLED = strict_bool("ADS_PAID_SOURCE_EXPORT_ENABLED")
ADS_PAID_SOURCE_PASSWORD_SHA256 = env("ADS_PAID_SOURCE_PASSWORD_SHA256", default="").strip()
ASEEL_WEBSITE_LINK_KEY_SHA256 = env("ASEEL_WEBSITE_LINK_KEY_SHA256", default="").strip()
ADS_BOOKING_REGISTER_ENABLED = strict_bool("ADS_BOOKING_REGISTER_ENABLED")
ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED = strict_bool(
    "ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED"
)
ADS_BOOKING_REGISTER_PASSWORD = env("ADS_BOOKING_REGISTER_PASSWORD", default="")
ADS_BOOKING_REGISTER_CREDENTIAL = env("ADS_BOOKING_REGISTER_CREDENTIAL", default="").strip()
ADS_HOSTAWAY_IDENTITY_ENABLED = strict_bool("ADS_HOSTAWAY_IDENTITY_ENABLED")
ADS_SITE_FACTS_ENABLED = strict_bool("ADS_SITE_FACTS_ENABLED")
ADS_SITE_OWNER_ACCEPTANCE_ENABLED = strict_bool("ADS_SITE_OWNER_ACCEPTANCE_ENABLED")
ADS_SITE_FACTS_URL = env("ADS_SITE_FACTS_URL", default="")
ADS_WHATSAPP_CLICK_CONSENT_ENABLED = strict_bool("ADS_WHATSAPP_CLICK_CONSENT_ENABLED")
ADS_WHATSAPP_CLICK_CAPTURE_ENABLED = strict_bool("ADS_WHATSAPP_CLICK_CAPTURE_ENABLED")
ADS_WHATSAPP_CLICK_RETENTION_ENABLED = strict_bool("ADS_WHATSAPP_CLICK_RETENTION_ENABLED")
ADS_WHATSAPP_CLICK_EXPORT_ENABLED = strict_bool("ADS_WHATSAPP_CLICK_EXPORT_ENABLED")
ADS_WHATSAPP_PURCHASE_CONSENT_KEY = env("ADS_WHATSAPP_PURCHASE_CONSENT_KEY", default="")
ADS_WHATSAPP_PURCHASE_EXPORT_FROM = env("ADS_WHATSAPP_PURCHASE_EXPORT_FROM", default="")
ADS_WHATSAPP_PURCHASE_WRITER_PASSWORD = env("ADS_WHATSAPP_PURCHASE_WRITER_PASSWORD", default="")
ADS_WHATSAPP_CLICK_KEY = env("ADS_WHATSAPP_CLICK_KEY", default="").strip()
ADS_WHATSAPP_CLICK_PURCHASE_WINDOW_DAYS = env.int(
    "ADS_WHATSAPP_CLICK_PURCHASE_WINDOW_DAYS", default=0
)

CELERY_BEAT_SCHEDULE = build_beat_schedule(globals())

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "payment_capabilities": {"()": "apps.core.payment_log_filter.PaymentCapabilityFilter"},
    },
    "formatters": {
        "structured": {
            "format": ("time={asctime} level={levelname} logger={name} message={message}"),
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "structured",
            "filters": ["payment_capabilities"],
        },
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "gunicorn.access": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.server": {"filters": ["payment_capabilities"], "level": "INFO"},
        "django.security.csrf": {
            "handlers": ["console"],
            "filters": ["payment_capabilities"],
            "level": "WARNING",
            "propagate": False,
        },
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "httpx": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "apps.integrations.hostaway": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}
