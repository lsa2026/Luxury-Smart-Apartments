"""Root URL configuration."""

from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from apps.accounts.views import LoginView
from apps.core.admin_views import customer_overview
from apps.core.owner_supabase_views import owner_supabase_reader
from apps.core.paid_feed_views import paid_purchase_csv
from apps.core.seo import robots_txt, sitemap_xml
from apps.core.views import service_worker
from apps.loyalty.invitation_links import invitation_shortlink
from apps.notifications.views import admin_landing
from apps.payments.apple_pay_domain import apple_pay_domain_association
from apps.properties.short_links import catalogue_short_link
from apps.reservations.views import AvailabilitySearchView

urlpatterns = [
    path("integrations/google-ads/paid-purchases.csv", paid_purchase_csv, name="paid_purchase_csv"),
    path("i/<slug:code>/", invitation_shortlink, name="loyalty_invite_short"),
    # Some providers and old links use allauth's conventional login URL.
    # Route it to our branded customer view rather than allauth's plain page.
    path("accounts/login/", LoginView.as_view(), name="branded_account_login"),
    path("accounts/", include("allauth.urls")),
    path("", include("apps.accounts.urls")),
    path("payments/", include("apps.payments.urls")),
    path("", include("apps.notifications.urls")),
    path("", include("apps.core.marketing_urls")),
    path("", include("apps.properties.admin_urls")),
    path("admin/customers/", customer_overview, name="admin_customers"),
    path("admin/operations/supabase/", owner_supabase_reader, name="owner_supabase_reader"),
    path(
        "admin/operations/supabase/<slug:project_key>/<slug:table_key>/",
        owner_supabase_reader,
        name="owner_supabase_relation",
    ),
    path("admin/loyalty/", include("apps.loyalty.urls")),
    path("admin/", admin_landing, name="admin_landing"),
    path("admin/", admin.site.urls),
    path("service-worker.js", service_worker, name="service_worker"),
    path("sitemap.xml", sitemap_xml, name="sitemap"),
    path("robots.txt", robots_txt, name="robots"),
    path(
        ".well-known/apple-developer-merchantid-domain-association",
        apple_pay_domain_association,
        name="apple_pay_domain_association",
    ),
    path(
        ".well-known/apple-developer-merchantid-domain-association.txt",
        apple_pay_domain_association,
        name="apple_pay_domain_association_txt",
    ),
    path(
        "properties/search-availability/",
        AvailabilitySearchView.as_view(),
        name="legacy_search_availability",
    ),
    path("reservations/", include("apps.reservations.urls")),
    path("integrations/", include("apps.integrations.urls")),
    path("i18n/", include("django.conf.urls.i18n")),
]

urlpatterns += i18n_patterns(
    path("", include("apps.core.urls")),
    path("p/<slug:code>/", catalogue_short_link, name="property_short_calendar"),
    path(
        "p/<slug:code>/photos/",
        catalogue_short_link,
        {"photos": True},
        name="property_short_gallery",
    ),
    path("properties/", include("apps.properties.urls")),
    path("reviews/", include("apps.reviews.urls")),
    prefix_default_language=True,
)

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

handler400 = "apps.core.views.error_400"
handler403 = "apps.core.views.error_403"
handler404 = "apps.core.views.error_404"
handler500 = "apps.core.views.error_500"
