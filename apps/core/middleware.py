"""Small, dependency-free browser security header middleware."""

import secrets
from collections.abc import Callable

from django.conf import settings
from django.db import DatabaseError
from django.db.models import F
from django.http import HttpRequest, HttpResponse, HttpResponsePermanentRedirect
from django.shortcuts import render
from django.urls import Resolver404, resolve
from django.utils import timezone

from .models import LegacyRedirect

PUBLIC_LOCALIZED_VIEW_NAMES = frozenset(
    {
        "core:home",
        "core:about",
        "core:faq",
        "core:contact",
        "core:terms",
        "core:rewards_terms",
        "core:house_rules",
        "core:privacy",
        "core:cancellation",
        "core:cookies",
        "properties:list",
        "properties:gallery",
        "properties:detail",
        "reviews:list",
    }
)

CLARITY_PUBLIC_VIEW_NAMES = frozenset(
    {
        "core:home",
        "core:about",
        "core:faq",
        "core:terms",
        "core:house_rules",
        "core:privacy",
        "core:cancellation",
        "core:cookies",
        "properties:list",
        "properties:detail",
    }
)


class GuestJourneyLanguageMiddleware:
    """Remember a public language URL for later unprefixed guest pages.

    LocaleMiddleware already selects the prefix for this response. Persist only
    a successfully resolved public page, never an API, callback or admin request.
    No provider request or session/database write is needed.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        language = request.path_info.split("/", 2)[1]
        match = request.resolver_match
        if (
            request.method in {"GET", "HEAD"}
            and response.status_code == 200
            and response.get("Content-Type", "").startswith("text/html")
            and match is not None
            and match.view_name in PUBLIC_LOCALIZED_VIEW_NAMES
            and language in dict(settings.LANGUAGES)
            and request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME) != language
        ):
            response.set_cookie(
                settings.LANGUAGE_COOKIE_NAME,
                language,
                max_age=settings.LANGUAGE_COOKIE_AGE,
                path=settings.LANGUAGE_COOKIE_PATH,
                domain=settings.LANGUAGE_COOKIE_DOMAIN,
                secure=settings.LANGUAGE_COOKIE_SECURE,
                httponly=settings.LANGUAGE_COOKIE_HTTPONLY,
                samesite=settings.LANGUAGE_COOKIE_SAMESITE,
            )
        return response


class PublicLanguagePrefixRedirectMiddleware:
    """Move old unprefixed public URLs to the Arabic canonical URL."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if response.status_code != 404 or request.method not in {"GET", "HEAD"}:
            return response

        default_language = settings.LANGUAGE_CODE.split("-")[0]
        candidate = f"/{default_language}{request.path}"
        candidates = (candidate, f"{candidate}/") if not candidate.endswith("/") else (candidate,)
        for destination_path in candidates:
            try:
                match = resolve(destination_path)
            except Resolver404:
                continue
            if match.view_name in PUBLIC_LOCALIZED_VIEW_NAMES:
                candidate = destination_path
                break
        else:
            return response
        if match.view_name not in PUBLIC_LOCALIZED_VIEW_NAMES:
            return response

        query_string = request.META.get("QUERY_STRING", "")
        destination = f"{candidate}?{query_string}" if query_string else candidate
        return HttpResponsePermanentRedirect(destination)


class LegacyRedirectMiddleware:
    """Resolve approved exact legacy paths after Django returns a 404."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if (
            response.status_code != 404
            or request.method not in {"GET", "HEAD"}
            or request.path.startswith(LegacyRedirect.PROTECTED_PREFIXES)
        ):
            return response
        try:
            redirect = LegacyRedirect.objects.only(
                "pk",
                "destination_path",
                "redirect_type",
            ).get(source_path=request.path, is_active=True)
        except (LegacyRedirect.DoesNotExist, DatabaseError):
            return response

        try:
            LegacyRedirect.objects.filter(pk=redirect.pk).update(
                hit_count=F("hit_count") + 1,
                last_hit_at=timezone.now(),
            )
        except DatabaseError:
            pass

        if redirect.redirect_type == LegacyRedirect.RedirectType.GONE:
            request._disable_google_integrations = True
            return render(request, "errors/410.html", status=410)
        redirect_response = HttpResponse(status=redirect.redirect_type)
        redirect_response["Location"] = redirect.destination_path
        return redirect_response


class SecurityHeadersMiddleware:
    """Apply a conservative baseline CSP and Permissions Policy."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        request.csp_nonce = secrets.token_urlsafe(18)
        response = self.get_response(request)
        public_map_page = bool(getattr(request, "_public_map_enabled", False))
        trustindex_widget_page = bool(getattr(request, "_trustindex_widget_enabled", False))
        property_admin_map = request.path.startswith("/admin/properties/property/")
        location_map_page = public_map_page or property_admin_map
        image_sources = " ".join(
            source
            for source in settings.HOSTAWAY_IMAGE_CSP_SOURCES
            if source.startswith("https://") and ";" not in source
        )
        if location_map_page:
            image_sources = f"{image_sources} https://tile.openstreetmap.org"
        if trustindex_widget_page:
            image_sources = " ".join(
                (
                    image_sources,
                    "https://cdn.trustindex.io",
                    "https://lh3.googleusercontent.com",
                    "https://graph.facebook.com",
                    "https://xx.bstatic.com",
                )
            )
        style_sources = (
            "'self' 'unsafe-inline'"
            if request.path.startswith("/admin/") or public_map_page
            else "'self'"
        )
        google_allowed = (
            settings.GOOGLE_INTEGRATIONS_ENABLED
            and not request.path.startswith(("/admin/", "/health/", "/integrations/"))
            and not getattr(request, "_disable_google_integrations", False)
        )
        script_sources = ["'self'", f"'nonce-{request.csp_nonce}'"]
        connect_sources = ["'self'"]
        frame_sources = ["'self'"]
        if (
            settings.CONTACT_TURNSTILE_ENABLED
            and request.resolver_match is not None
            and request.resolver_match.view_name == "core:contact"
        ):
            script_sources.append("https://challenges.cloudflare.com")
            frame_sources.append("https://challenges.cloudflare.com")
        google_image_sources: list[str] = []
        if getattr(request, "_public_osm_embed", False):
            frame_sources.append("https://www.openstreetmap.org")
        form_action_sources = ["'self'"]
        guest_sign_in_page = request.path in {
            "/login/",
            "/register/",
            "/accounts/login/",
            "/accounts/signup/",
        }
        # Browsers can enforce form-action on the OAuth POST redirect, not
        # only the local form target. Allow exact provider origins solely on
        # sign-in pages and their enabled provider's login endpoint.
        if settings.APPLE_SIGN_IN_ENABLED and (
            guest_sign_in_page or request.path == "/accounts/apple/login/"
        ):
            form_action_sources.append("https://appleid.apple.com")
        if settings.GOOGLE_SIGN_IN_ENABLED and (
            guest_sign_in_page or request.path == "/accounts/google/login/"
        ):
            form_action_sources.append("https://accounts.google.com")
        font_sources = ["'self'"]
        worker_sources = ["'self'"]
        if getattr(request, "_nearby_map_enabled", False):
            # Maps JS + Places UI Kit, only on approved opt-in property pages.
            # Google currently requires eval/Blob workers; not enabled globally.
            script_sources.extend(
                [
                    "'unsafe-eval'",
                    "https://maps.googleapis.com",
                    "https://maps.gstatic.com",
                ]
            )
            connect_sources.extend(
                [
                    "https://maps.googleapis.com",
                    "https://places.googleapis.com",
                    "https://placewidgets.googleapis.com",
                    "https://maps.gstatic.com",
                    "https://www.google.com",
                    "data:",
                    "blob:",
                ]
            )
            image_sources += (
                " https://maps.googleapis.com https://maps.gstatic.com"
                " https://lh3.googleusercontent.com https://lh4.googleusercontent.com"
                " https://streetviewpixels-pa.googleapis.com"
                " https://mt0.google.com https://mt1.google.com"
                " https://mt2.google.com https://mt3.google.com"
            )
            style_sources += " https://fonts.googleapis.com"
            font_sources.append("https://fonts.gstatic.com")
            frame_sources.append("https://www.google.com")
            worker_sources.append("blob:")
        if trustindex_widget_page:
            # Trustindex injects its verified-review slider and stylesheet at
            # runtime. This exception applies only to pages that render an
            # approved property/general widget, not to the rest of the site.
            script_sources.append("https://cdn.trustindex.io")
            connect_sources.append("https://cdn.trustindex.io")
            style_sources = f"{style_sources} 'unsafe-inline' https://cdn.trustindex.io"
        hyperpay_page = settings.HYPERPAY_ENABLED and (
            request.path.startswith("/payments/hyperpay/")
            or getattr(request, "_hyperpay_checkout_enabled", False)
        )
        if hyperpay_page:
            script_sources.append(settings.HYPERPAY_WIDGET_ORIGIN)
            connect_sources.append(settings.HYPERPAY_WIDGET_ORIGIN)
            frame_sources.append(settings.HYPERPAY_WIDGET_ORIGIN)
            form_action_sources.append(settings.HYPERPAY_WIDGET_ORIGIN)
            font_sources.extend(["data:", settings.HYPERPAY_WIDGET_ORIGIN])
            image_sources = f"{image_sources} {settings.HYPERPAY_WIDGET_ORIGIN}"
            # COPYandPAY creates a runtime stylesheet and inserts its widget rules
            # into it. Keep this relaxation isolated to the hosted payment route.
            style_sources = f"{style_sources} 'unsafe-inline' {settings.HYPERPAY_WIDGET_ORIGIN}"
            if getattr(request, "_apple_pay_checkout_enabled", False):
                # COPYandPAY loads Apple's versioned SDK with SRI. Its button
                # and cross-browser code overlay use Apple's own CDN iframe.
                # No wildcard, unsafe-eval or new form-action destination.
                apple_origin = "https://applepay.cdn-apple.com"
                script_sources.append(apple_origin)
                connect_sources.append(apple_origin)
                frame_sources.append(apple_origin)
                image_sources = f"{image_sources} {apple_origin}"
                style_sources = f"{style_sources} {apple_origin}"
        if google_allowed and (
            settings.GOOGLE_TAG_MANAGER_ENABLED or settings.GOOGLE_ANALYTICS_ENABLED
        ):
            script_sources.append("https://www.googletagmanager.com")
            connect_sources.extend(
                [
                    "https://www.googletagmanager.com",
                    "https://www.google-analytics.com",
                    "https://region1.google-analytics.com",
                    "https://analytics.google.com",
                ]
            )
            google_image_sources.extend(
                [
                    "https://www.googletagmanager.com",
                    "https://www.google-analytics.com",
                ]
            )
        if google_allowed and settings.GOOGLE_TAG_MANAGER_ENABLED:
            frame_sources.append("https://www.googletagmanager.com")
            if (
                request.resolver_match is not None
                and request.resolver_match.view_name in PUBLIC_LOCALIZED_VIEW_NAMES
            ):
                # GTM calls our consent-gated public-page bridge. Never allow the
                # Meta SDK on payment returns or private reservation/account pages.
                script_sources.append("https://connect.facebook.net")
                connect_sources.append("https://www.facebook.com")
                google_image_sources.append("https://www.facebook.com")
        if google_allowed and settings.GOOGLE_ADS_ENABLED:
            script_sources.extend(
                [
                    "https://www.googleadservices.com",
                    "https://www.google.com",
                ]
            )
            connect_sources.extend(
                [
                    "https://www.googleadservices.com",
                    "https://www.google.com",
                    "https://googleads.g.doubleclick.net",
                    # Google Ads and GA4 advertising features send collection
                    # beacons through additional, documented DoubleClick and
                    # Google endpoints (including stats.g.doubleclick.net).
                    "https://*.g.doubleclick.net",
                    "https://*.google.com",
                    "https://www.google.com.sa",
                    "https://pagead2.googlesyndication.com",
                    "https://ad.doubleclick.net",
                ]
            )
            frame_sources.extend(
                [
                    "https://www.google.com",
                    "https://td.doubleclick.net",
                ]
            )
            google_image_sources.extend(
                [
                    "https://www.google.com",
                    "https://googleads.g.doubleclick.net",
                    "https://*.g.doubleclick.net",
                    "https://*.google.com",
                    "https://www.google.com.sa",
                    "https://pagead2.googlesyndication.com",
                    "https://www.googleadservices.com",
                ]
            )
        if (
            google_allowed
            and settings.GOOGLE_TAG_MANAGER_ENABLED
            and request.method == "GET"
            and response.status_code == 200
            and not request.GET
            and request.resolver_match is not None
            and request.resolver_match.view_name in CLARITY_PUBLIC_VIEW_NAMES
        ):
            # GTM loads a same-origin external consent bridge: never enable
            # unsafe-inline/eval. Private/payment/error/query pages keep the
            # original policy. Runtime also gates consent, URL and referrer.
            script_sources.extend(["https://www.clarity.ms", "https://scripts.clarity.ms"])
            connect_sources.append("https://*.clarity.ms")
            google_image_sources.extend(["https://*.clarity.ms", "https://c.bing.com"])
        if google_image_sources:
            image_sources = f"{image_sources} {' '.join(google_image_sources)}"
        response.setdefault(
            "Content-Security-Policy",
            (
                "default-src 'self'; base-uri 'self'; "
                f"form-action {' '.join(form_action_sources)}; "
                "frame-ancestors 'none'; object-src 'none'; "
                f"img-src 'self' data: {image_sources}; "
                f"style-src {style_sources}; "
                f"script-src {' '.join(script_sources)}; "
                f"connect-src {' '.join(connect_sources)}; "
                f"frame-src {' '.join(frame_sources)}; "
                f"font-src {' '.join(font_sources)}; "
                f"worker-src {' '.join(worker_sources)}"
            ),
        )
        response.setdefault(
            "Permissions-Policy",
            (
                "camera=(), microphone=(), geolocation=(), payment=(self)"
                if hyperpay_page
                else "camera=(), microphone=(), geolocation=(), payment=()"
            ),
        )
        return response
