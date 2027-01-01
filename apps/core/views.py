"""Public marketing and content views backed by local PostgreSQL data."""

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Prefetch
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import translation
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import TemplateView

from apps.properties.cities import supported_city_rows
from apps.properties.models import Property, PropertyImage
from apps.properties.sana import LISTING_ID as SANA_LISTING_ID
from apps.reservations.forms import AvailabilitySearchForm, ReservationAccessForm
from apps.reservations.security import is_rate_limited

from . import contact_challenge
from .forms import ContactForm
from .guest_documents import PRIVACY_TITLES, UI, document_language, guest_documents
from .models import ContactMessage, FAQItem, SiteInterfaceImage, SitePage, SiteSetting


def service_worker(request: HttpRequest) -> HttpResponse:
    """Serve a harmless root worker for browsers with an older local registration."""
    del request
    response = HttpResponse(
        "self.addEventListener('install', event => self.skipWaiting());\n"
        "self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));\n",
        content_type="application/javascript; charset=utf-8",
    )
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response["Service-Worker-Allowed"] = "/"
    return response


def _card_image_queryset() -> object:
    return PropertyImage.objects.public().order_by(
        "-is_cover",
        "sort_order",
        "hostaway_sort_order",
        "id",
    )


def _cities_with_hero_images() -> list[dict[str, object]]:
    """Return the supported cities, each carrying its own photograph if one is set.

    A city without a nominated hero simply has ``None`` here, and the template
    falls back to a stock photograph, so the home page never breaks on a city
    whose properties have not been curated yet.
    """
    heroes: dict[str, PropertyImage] = {}
    for image in PropertyImage.objects.city_heroes():
        heroes.setdefault(image.property.city, image)
    return [{**row, "hero": heroes.get(row["city"])} for row in supported_city_rows()]


class HomeView(TemplateView):
    template_name = "core/home.html"

    def dispatch(
        self,
        request: HttpRequest,
        *args: object,
        **kwargs: object,
    ) -> HttpResponse:
        request._trustindex_widget_enabled = True
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs: object) -> dict[str, object]:
        context = super().get_context_data(**kwargs)
        language = (translation.get_language() or "ar").split("-")[0]
        hero_image = SiteInterfaceImage.objects.filter(
            placement=SiteInterfaceImage.Placement.HOME_HERO,
            is_active=True,
        ).first()
        hero_alt = ""
        hero_og_url = ""
        if hero_image:
            hero_alt = (
                getattr(hero_image, f"alt_text_{language}", "")
                or hero_image.alt_text_en
                or hero_image.alt_text_ar
            )
            hero_og_url = self.request.build_absolute_uri(hero_image.image.url)
        home_properties = (
            Property.objects.public()
            .prefetch_related(
                Prefetch(
                    "images",
                    queryset=_card_image_queryset()[:5],
                    to_attr="_public_images",
                )
            )
            .order_by("-is_featured", "sort_order", "id")
        )
        featured_properties = list(home_properties[:6])
        if all(item.hostaway_listing_id != SANA_LISTING_ID for item in featured_properties):
            featured_properties.extend(home_properties.filter(hostaway_listing_id=SANA_LISTING_ID))
        context.update(
            {
                "featured_properties": featured_properties,
                "hero_property": featured_properties[0] if featured_properties else None,
                "home_hero_image": hero_image,
                "home_hero_alt": hero_alt,
                "home_hero_og_url": hero_og_url,
                "trustindex_general_widget_id": {
                    "ar": "cf56bfb80db642820b86b5cdc90",
                    "en": "018647b80f89428a137637d5e0f",
                    "fr": "018647b80f89428a137637d5e0f",
                }.get(
                    (translation.get_language() or "ar").split("-")[0],
                    "018647b80f89428a137637d5e0f",
                ),
                "cities": _cities_with_hero_images(),
                "availability_form": AvailabilitySearchForm(),
                "reservation_access_form": ReservationAccessForm(),
            }
        )
        return context


class ContentPageView(TemplateView):
    template_name = "core/content_page.html"
    page_slug = ""

    def get_template_names(self) -> list[str]:
        template_map = {
            "about": "core/about.html",
            "terms": "legal/terms.html",
            "house-rules": "legal/house_rules.html",
            "privacy": "legal/privacy.html",
            "cancellation": "legal/cancellation_policy.html",
            "cookies": "legal/cookies.html",
        }
        return [template_map.get(self.page_slug, self.template_name)]

    def get_context_data(self, **kwargs: object) -> dict[str, object]:
        context = super().get_context_data(**kwargs)
        if self.page_slug in {"terms", "house-rules", "privacy"}:
            documents = guest_documents()
            document = documents["house_rules" if self.page_slug == "house-rules" else "terms"]
            if self.page_slug == "privacy":
                # Preserve the existing privacy URL, with the same notice as
                # the main document rather than leaving contradictory copies.
                document = dict(document)
                document["title"] = PRIVACY_TITLES[document_language()]
                sections = document["body"].split("\n\n## ")
                document["body"] = "\n\n## ".join(sections[9:12])
                document["body"] = "## " + document["body"]
            context["page"] = SitePage(
                slug=self.page_slug,
                **{
                    f"{prefix}_{language}": value
                    for language in ("ar", "en", "fr")
                    for prefix, value in (
                        ("title", document["title"]),
                        ("body", document["body"]),
                        ("meta_description", document["title"]),
                    )
                },
            )
            context["legal_document"] = document
            context["legal_ui"] = UI[document_language()]
            return context
        context["page"] = get_object_or_404(
            SitePage,
            slug=self.page_slug,
            is_published=True,
        )
        return context


class FAQView(TemplateView):
    template_name = "core/faq.html"

    def get_context_data(self, **kwargs: object) -> dict[str, object]:
        context = super().get_context_data(**kwargs)
        # Site-wide questions only: one tied to a property belongs on that
        # property's page, where it has the context that makes it answerable.
        items = FAQItem.objects.filter(is_active=True, property__isnull=True)
        groups: dict[str, dict[str, object]] = {}
        for item in items:
            group = groups.setdefault(
                item.category,
                {"label": item.get_category_display(), "items": []},
            )
            group["items"].append(item)
        context["faq_items"] = items
        context["faq_groups"] = list(groups.values())
        site_setting = SiteSetting.objects.order_by("pk").first()
        context["default_check_in_hour"] = getattr(site_setting, "default_check_in_hour", None)
        context["default_check_out_hour"] = getattr(site_setting, "default_check_out_hour", None)
        return context


class ContactView(View):
    http_method_names = ["get", "post"]

    @staticmethod
    def _context(form: ContactForm, **extra: object) -> dict[str, object]:
        return {
            "contact_form": form,
            "contact_challenge": contact_challenge.widget_context(),
            "page": get_object_or_404(
                SitePage,
                slug="contact",
                is_published=True,
            ),
            **extra,
        }

    def get(self, request: HttpRequest) -> HttpResponse:
        return render(
            request,
            "core/contact.html",
            self._context(ContactForm()),
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        # Unpublishing the contact page must also reject direct/previously
        # loaded form submissions before saving a message or queuing mail.
        get_object_or_404(SitePage, slug="contact", is_published=True)
        if is_rate_limited(
            request,
            scope="contact",
            requests=settings.CONTACT_RATE_LIMIT_REQUESTS,
            window=settings.CONTACT_RATE_LIMIT_WINDOW,
        ):
            return render(
                request,
                "core/contact.html",
                self._context(ContactForm(request.POST), rate_limited=True),
                status=429,
            )
        form = ContactForm(request.POST)
        if not form.is_valid():
            return render(
                request,
                "core/contact.html",
                self._context(form),
                status=400,
            )
        challenge_error = contact_challenge.verify(request.POST.get("cf-turnstile-response", ""))
        if challenge_error:
            return render(
                request,
                "core/contact.html",
                self._context(form, challenge_error=contact_challenge.message(challenge_error)),
                status=503 if challenge_error == "unavailable" else 400,
            )
        with transaction.atomic():
            contact_message = ContactMessage.objects.create(
                name=form.cleaned_data["name"],
                email=form.cleaned_data["email"],
                phone=form.cleaned_data["phone"],
                subject=form.cleaned_data["subject"],
                message=form.cleaned_data["message"],
                language=translation.get_language() or "ar",
            )
            from apps.notifications.services.events import handle_contact_created

            transaction.on_commit(
                lambda: handle_contact_created(
                    contact_message.pk,
                    email=contact_message.email,
                    language=contact_message.language,
                )
            )
        messages.success(request, _("Your message has been received."))
        request.session["analytics_event"] = "generate_lead"
        return redirect("core:contact")


def error_400(request: HttpRequest, exception: Exception) -> HttpResponse:
    request._disable_google_integrations = True
    return render(request, "errors/400.html", {"error_code": 400}, status=400)


def error_403(request: HttpRequest, exception: Exception) -> HttpResponse:
    request._disable_google_integrations = True
    return render(request, "errors/403.html", {"error_code": 403}, status=403)


def error_404(request: HttpRequest, exception: Exception) -> HttpResponse:
    request._disable_google_integrations = True
    return render(request, "errors/404.html", {"error_code": 404}, status=404)


def error_500(request: HttpRequest) -> HttpResponse:
    request._disable_google_integrations = True
    return render(request, "errors/500.html", {"error_code": 500}, status=500)


def error_429(request: HttpRequest) -> HttpResponse:
    request._disable_google_integrations = True
    return render(request, "errors/429.html", {"error_code": 429}, status=429)


def error_503(request: HttpRequest) -> HttpResponse:
    request._disable_google_integrations = True
    return render(request, "errors/503.html", {"error_code": 503}, status=503)
