from django.urls import path

from apps.loyalty.booking_ui import booking_points
from apps.loyalty.checkout_account import booking_account
from apps.notifications import manual_guest_api

from . import sama_booking_api, sama_invoice_api, stay_extension_communications
from .address_places import CheckoutAddressDetailsView, CheckoutAddressView
from .phone_views import booking_phone_format
from .telegram_views import activate as telegram_activate
from .views import (
    AvailabilitySearchView,
    BookingIntentDetailView,
    BookingQuoteDetailView,
    GuestDetailsView,
    GuestPhoneValidationView,
    ModificationCreateView,
    ModificationDetailView,
    PropertyCalendarAvailabilityView,
    ReservationAccessLinkView,
    ReservationAccessView,
    ReservationLogoutView,
    ReservationManageView,
)

app_name = "reservations"

urlpatterns = [
    path(
        "sama/admin-guest-message/",
        manual_guest_api.document,
        name="sama_admin_guest_message_source",
    ),
    path(
        "sama/admin-guest-message-record/",
        manual_guest_api.record,
        name="sama_admin_guest_message_record",
    ),
    path(
        "stay-extensions/health/",
        stay_extension_communications.health,
        name="stay_extension_health",
    ),
    path(
        "stay-extensions/<uuid:extension_id>/context/",
        stay_extension_communications.read_context,
        name="stay_extension_context",
    ),
    path("phone-format/", booking_phone_format, name="booking_phone_format"),
    path("manage/<str:public_reference>/telegram/", telegram_activate, name="telegram_activation"),
    path("requests/<str:public_reference>/account/", booking_account, name="booking_account"),
    path("requests/<str:public_reference>/points/", booking_points, name="booking_points"),
    path(
        "quotes/<str:reference>/phone-check/",
        GuestPhoneValidationView.as_view(),
        name="phone_check",
    ),
    path("sama/health/", sama_booking_api.health, name="sama_health"),
    path("sama/invoice-options/", sama_invoice_api.options, name="sama_invoice_options"),
    path("sama/invoice-send/", sama_invoice_api.send, name="sama_invoice_send"),
    path("sama/invoice-status/", sama_invoice_api.status, name="sama_invoice_status"),
    path("sama/invoice-document/", sama_invoice_api.document, name="sama_invoice_document"),
    path("sama/invoice-record/", sama_invoice_api.record, name="sama_invoice_record"),
    path("sama/guest-context/", sama_booking_api.guest_context, name="sama_guest_context"),
    path(
        "sama/day-use-availability/",
        sama_booking_api.day_use_availability,
        name="sama_day_use_availability",
    ),
    path("sama/guest-history/", sama_booking_api.guest_history, name="sama_guest_history"),
    path(
        "sama/next-availability/", sama_booking_api.next_availability, name="sama_next_availability"
    ),
    path("sama/prepare/", sama_booking_api.prepare, name="sama_prepare"),
    path("sama/<uuid:request_id>/", sama_booking_api.status, name="sama_status"),
    path("sama/<uuid:request_id>/confirm/", sama_booking_api.confirm, name="sama_confirm"),
    path(
        "quotes/<str:reference>/address-suggestions/",
        CheckoutAddressView.as_view(),
        name="address_suggestions",
    ),
    path(
        "quotes/<str:reference>/address-details/",
        CheckoutAddressDetailsView.as_view(),
        name="address_details",
    ),
    path(
        "calendar/<slug:slug>/",
        PropertyCalendarAvailabilityView.as_view(),
        name="calendar_availability",
    ),
    path("quotes/", AvailabilitySearchView.as_view(), name="quote_create"),
    path(
        "quotes/<str:reference>/",
        BookingQuoteDetailView.as_view(),
        name="quote_detail",
    ),
    path(
        "quotes/<str:reference>/guest-details/",
        GuestDetailsView.as_view(),
        name="guest_details",
    ),
    path(
        "requests/<str:public_reference>/",
        BookingIntentDetailView.as_view(),
        name="intent_detail",
    ),
    path(
        "manage/",
        ReservationAccessView.as_view(),
        name="manage_access",
    ),
    path(
        "manage/access/<str:token>/",
        ReservationAccessLinkView.as_view(),
        name="manage_access_link",
    ),
    path(
        "manage/logout/",
        ReservationLogoutView.as_view(),
        name="manage_logout",
    ),
    path(
        "manage/<str:public_reference>/",
        ReservationManageView.as_view(),
        name="manage",
    ),
    path(
        "manage/<str:public_reference>/<str:action>/",
        ModificationCreateView.as_view(),
        name="modification_create",
    ),
    path(
        "modifications/<str:public_reference>/",
        ModificationDetailView.as_view(),
        name="modification_detail",
    ),
]
