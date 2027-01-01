"""Isolated settings used only by the local automated test suite."""

import os

os.environ["CONTACT_AI_PROVIDER"] = "sma"
os.environ["CONTACT_GEMINI_API_KEY"] = ""
os.environ["ADS_PAID_SOURCE_SYNC_ENABLED"] = "false"
os.environ["ADS_PAID_SOURCE_EXPORT_ENABLED"] = "false"
os.environ["ADS_PAID_SOURCE_PASSWORD_SHA256"] = ""
os.environ["ASEEL_WEBSITE_LINK_KEY_SHA256"] = ""
os.environ["ADS_BOOKING_REGISTER_ENABLED"] = "false"
os.environ["ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED"] = "false"
os.environ["ADS_BOOKING_REGISTER_PASSWORD"] = ""
os.environ["ADS_BOOKING_REGISTER_CREDENTIAL"] = ""
os.environ["ADS_HOSTAWAY_IDENTITY_ENABLED"] = "false"
os.environ["ADS_SITE_FACTS_ENABLED"] = "false"
os.environ["ADS_SITE_OWNER_ACCEPTANCE_ENABLED"] = "false"
os.environ["ADS_SITE_FACTS_URL"] = ""
os.environ["ADS_WHATSAPP_CLICK_CONSENT_ENABLED"] = "false"
os.environ["ADS_WHATSAPP_CLICK_CAPTURE_ENABLED"] = "false"
os.environ["ADS_WHATSAPP_CLICK_RETENTION_ENABLED"] = "false"
os.environ["ADS_WHATSAPP_CLICK_EXPORT_ENABLED"] = "false"
os.environ["ADS_WHATSAPP_CLICK_KEY"] = ""
os.environ["ADS_WHATSAPP_CLICK_PURCHASE_WINDOW_DAYS"] = "0"

os.environ.setdefault("DJANGO_SECRET_KEY", "test-only-secret-key-not-for-production")
os.environ.setdefault("DJANGO_DEBUG", "False")
os.environ.setdefault("DJANGO_ALLOWED_HOSTS", "testserver,localhost")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
# Automated tests must never inherit real provider credentials from a developer's .env.
os.environ["HYPERPAY_ENABLED"] = "false"
os.environ["ADMIN_INVOICE_YCLOUD_ENABLED"] = "false"
os.environ["N8N_WEBSITE_MESSAGE_KEY"] = ""
os.environ["N8N_WEBSITE_MESSAGES_ENABLED"] = "false"
os.environ["DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED"] = "false"
os.environ["WEBSITE_FINANCIAL_STAGE_START_AT"] = ""
os.environ["N8N_WEBSITE_MESSAGES_CUTOVER_AT"] = ""
os.environ["HYPERPAY_ENTITY_ID"] = ""
os.environ["HYPERPAY_ACCESS_TOKEN"] = ""
os.environ["ULTRAMSG_ENABLED"] = "false"
os.environ["ULTRAMSG_INSTANCE_ID"] = ""
os.environ["ULTRAMSG_TOKEN"] = ""
os.environ["MORNING07_PAYMENT_HANDOFF_ENABLED"] = "false"
os.environ["MORNING07_UNIFIED_SOURCE_ENABLED"] = "false"
os.environ["MORNING07_PAYMENT_WEBHOOK_URL"] = ""
os.environ["ACCOUNT_WHATSAPP_AUTH_ENABLED"] = "false"
os.environ["ACCOUNT_WHATSAPP_AUTH_ISOLATED"] = "false"
os.environ["ACCOUNT_WHATSAPP_AUTH_PUBLIC"] = "false"
os.environ["ACCOUNT_WHATSAPP_AUTH_EMAILS"] = ""
os.environ["LOYALTY_RETAIN_ACCEPTANCE_EXCEPTION"] = "false"
os.environ["LOYALTY_WHATSAPP_NOTICES_ENABLED"] = "false"
os.environ["OPERATIONS_OWNER_ENFORCEMENT_ENABLED"] = "false"
os.environ["GOOGLE_SIGN_IN_ENABLED"] = "false"
os.environ["OWNER_SUPABASE_READER_ENABLED"] = "false"
os.environ["OWNER_SUPABASE_READER_CATALOG"] = ""
os.environ["OWNER_SUPABASE_READER_PROJECTS"] = ""
os.environ["OWNER_SUPABASE_READER_MANAGEMENT_TOKEN"] = ""
os.environ["APPLE_SIGN_IN_ENABLED"] = "false"
os.environ["GOOGLE_ROUTES_ENABLED"] = "false"
os.environ["GOOGLE_ROUTES_API_KEY"] = ""
os.environ["GOOGLE_ROUTES_REQUIRE_SHARED_CACHE"] = "false"
os.environ["GOOGLE_PLACES_ENABLED"] = "false"
os.environ["GOOGLE_PLACES_API_KEY"] = ""
os.environ["GOOGLE_PLACES_REQUIRE_SHARED_CACHE"] = "false"
os.environ["GOOGLE_NEARBY_ENABLED"] = "false"
os.environ["GOOGLE_MAPS_BROWSER_API_KEY"] = ""
# Tests exercise the operational event flow and must never inherit a local
# choice to mute it or to route mail through a real SMTP provider.
os.environ["NOTIFICATIONS_ENABLED"] = "true"
os.environ["EMAIL_LOCAL_SMTP_ENABLED"] = "false"

os.environ["DAY_USE08_ENABLED"] = "false"
os.environ["MESSAGE_SOURCE_AUTH_ENABLED"] = "false"
os.environ["MESSAGE_SOURCE_RELAY_ENABLED"] = "false"
os.environ["MESSAGE_PAYMENT_REQUEST_SOURCE_V2_ENABLED"] = "false"
os.environ["MESSAGE_PAYMENT_REQUEST_SOURCE_CUTOVER_AT"] = ""
os.environ["MESSAGE_RECEIPTS_ENABLED"] = "false"
os.environ["MESSAGE_SOURCE_CUTOVER_AT"] = ""
os.environ["WEBSITE_GUEST_MESSAGE_TRANSPORT"] = "ultramsg"
os.environ["TELEGRAM_STAY_MESSAGES_ENABLED"] = "false"
os.environ["TELEGRAM_STAY_RECEIPTS_ENABLED"] = "false"
os.environ["TELEGRAM_STAY_CUTOVER_AT"] = ""
os.environ["TELEGRAM_WORKGROUP_HANDOFF_ENABLED"] = "false"
os.environ["TELEGRAM_WORKGROUP_CUTOVER_AT"] = ""

from .development import *  # noqa: E402,F403

# Historical regressions opt out; the workgroup suites explicitly enable the owner policy.
TELEGRAM_WORKGROUP_ONLY_POLICY = False
