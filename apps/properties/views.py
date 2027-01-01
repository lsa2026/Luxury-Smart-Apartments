from urllib.parse import urlencode

from django.db.models import Prefetch, QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext as _
from django.views.generic import DetailView, ListView

from apps.core.models import FAQItem
from apps.core.seo import property_structured_data
from apps.reservations.forms import AvailabilitySearchForm
from apps.reservations.services.stay_policy import stay_policy_for
from apps.reviews.summary import rating_summary

from .cities import canonical_city, supported_city_choices
from .directions import airport_directions
from .forms import PropertyBrowseDatesForm
from .models import Property, PropertyAmenity, PropertyImage
from .nearby import nearby_config
from .sana import LISTING_ID as SANA_LISTING_ID
from .sana import guest_details as sana_guest_details
from .trustindex import full_review_widget_id


def _card_images() -> QuerySet[PropertyImage]:
    return PropertyImage.objects.public().order_by(
        "-is_cover",
        "sort_order",
        "hostaway_sort_order",
        "id",
    )


def _public_location_map(property_obj: Property) -> dict[str, str] | None:
    if (
        not property_obj.public_location_enabled
        or property_obj.public_location_latitude is None
        or property_obj.public_location_longitude is None
        or not property_obj.google_maps_cid.isdigit()
    ):
        return None
    latitude = format(property_obj.public_location_latitude, "f")
    longitude = format(property_obj.public_location_longitude, "f")
    return {
        "latitude": latitude,
        "longitude": longitude,
        "external_url": f"https://www.google.com/maps?cid={property_obj.google_maps_cid}",
    }


class PropertyListView(ListView):
    template_name = "properties/property_list.html"
    context_object_name = "properties"
    paginate_by = 9

    def get_queryset(self) -> QuerySet[Property]:
        queryset = Property.objects.public().prefetch_related(
            Prefetch(
                "images",
                queryset=_card_images()[:5],
                to_attr="_public_images",
            )
        )
        city = self.request.GET.get("city", "").strip()
        canonical_city_value = canonical_city(city)
        guests = self.request.GET.get("guests", "").strip()
        bedrooms = self.request.GET.get("bedrooms", "").strip()
        room_type = self.request.GET.get("room_type", "").strip()
        ordering = self.request.GET.get("ordering", "featured")
        if city:
            queryset = (
                queryset.filter(city=canonical_city_value)
                if canonical_city_value
                else queryset.none()
            )
        if guests.isdigit():
            queryset = queryset.filter(person_capacity__gte=int(guests))
        if bedrooms.isdigit():
            queryset = queryset.filter(bedrooms_number__gte=int(bedrooms))
        if room_type:
            queryset = queryset.filter(room_type=room_type)
        ordering_map = {
            "featured": ("-is_featured", "sort_order", "id"),
            "rating": ("-trustindex_rating", "-is_featured", "id"),
            "capacity": ("-person_capacity", "-is_featured", "id"),
        }
        return queryset.order_by(*ordering_map.get(ordering, ordering_map["featured"]))

    def get_context_data(self, **kwargs: object) -> dict[str, object]:
        self.request._local_public_context = True
        context = super().get_context_data(**kwargs)
        page_properties = list(context["properties"])
        context["properties"] = page_properties
        if context.get("page_obj") is not None:
            context["page_obj"].object_list = page_properties
        context["filter_cities"] = [
            {"value": value, "label": label}
            for value, label in supported_city_choices(translation.get_language() or "ar")
        ]
        context["filter_room_types"] = sorted(
            {item.room_type for item in page_properties if item.room_type}
        )
        browse_dates_form = PropertyBrowseDatesForm(self.request.GET or None)
        if browse_dates_form.is_valid():
            check_in = browse_dates_form.cleaned_data.get("check_in")
            check_out = browse_dates_form.cleaned_data.get("check_out")
            if check_in and check_out:
                guests = self.request.GET.get("guests", "").strip()
                detail_query = urlencode(
                    {
                        "source": "browse",
                        "check_in": check_in.isoformat(),
                        "check_out": check_out.isoformat(),
                        "guests": guests if guests.isdigit() and int(guests) > 0 else "2",
                    }
                )
                for property_obj in page_properties:
                    property_obj.browse_detail_url = (
                        f"{property_obj.get_absolute_url()}?{detail_query}"
                    )
        context["browse_dates_form"] = browse_dates_form
        context["active_filters"] = self.request.GET
        query = self.request.GET.copy()
        query.pop("page", None)
        context["pagination_query"] = f"{query.urlencode()}&" if query else ""
        return context


class PropertyDetailView(DetailView):
    template_name = "properties/property_detail.html"
    context_object_name = "property"
    slug_url_kwarg = "slug"

    def get_queryset(self) -> QuerySet[Property]:
        return Property.objects.public().prefetch_related(
            Prefetch(
                "images",
                queryset=_card_images(),
                to_attr="_public_images",
            ),
            Prefetch(
                "property_amenities",
                queryset=PropertyAmenity.objects.filter(
                    is_visible=True,
                    is_active_at_source=True,
                    amenity__is_active=True,
                )
                .select_related("amenity")
                .order_by("sort_order", "id"),
                to_attr="_public_amenities",
            ),
        )

    def get_context_data(self, **kwargs: object) -> dict[str, object]:
        self.request._local_public_context = True
        context = super().get_context_data(**kwargs)
        property_obj = self.object
        preserved_search = None
        preselected_search = None
        availability_form = AvailabilitySearchForm(property_obj=property_obj)
        if self.request.GET.get("source") == "availability":
            search_data = self.request.GET.copy()
            search_data["city"] = canonical_city(property_obj.city)
            search_data["property"] = str(property_obj.pk)
            preserved_form = AvailabilitySearchForm(
                search_data,
                property_obj=property_obj,
            )
            if preserved_form.is_valid():
                preserved_search = {
                    "city": preserved_form.cleaned_data["city"],
                    "property": property_obj,
                    "check_in": preserved_form.cleaned_data["check_in"],
                    "check_out": preserved_form.cleaned_data["check_out"],
                    "guests": preserved_form.cleaned_data["guests"],
                }
        elif self.request.GET.get("source") == "browse":
            browse_data = self.request.GET.copy()
            browse_data["city"] = canonical_city(property_obj.city)
            browse_data["property"] = str(property_obj.pk)
            browse_availability_form = AvailabilitySearchForm(
                browse_data,
                property_obj=property_obj,
            )
            if browse_availability_form.is_valid():
                preselected_search = {
                    "check_in": browse_availability_form.cleaned_data["check_in"],
                    "check_out": browse_availability_form.cleaned_data["check_out"],
                    "guests": browse_availability_form.cleaned_data["guests"],
                }
                availability_form = AvailabilitySearchForm(
                    initial={
                        "check_in": browse_availability_form.cleaned_data["check_in"],
                        "check_out": browse_availability_form.cleaned_data["check_out"],
                        "guests": browse_availability_form.cleaned_data["guests"],
                    },
                    property_obj=property_obj,
                )
        all_gallery_images = property_obj._public_images
        similar = list(
            Property.objects.public()
            .filter(city=property_obj.city)
            .exclude(pk=property_obj.pk)
            .prefetch_related(
                Prefetch(
                    "images",
                    queryset=_card_images()[:5],
                    to_attr="_public_images",
                )
            )[:3]
        )
        if len(similar) < 3:
            excluded = [property_obj.pk, *(item.pk for item in similar)]
            similar.extend(
                Property.objects.public()
                .exclude(pk__in=excluded)
                .prefetch_related(
                    Prefetch(
                        "images",
                        queryset=_card_images()[:5],
                        to_attr="_public_images",
                    )
                )[: 3 - len(similar)]
            )
        context.update(
            {
                "gallery_images": all_gallery_images[:5],
                "all_gallery_images": all_gallery_images,
                "visible_amenities": property_obj._public_amenities,
                "availability_form": availability_form,
                "preserved_search": preserved_search,
                "preselected_search": preselected_search,
                "stay_policy": stay_policy_for(property_obj),
                # One figure for the page and its structured data alike.
                "rating_summary": rating_summary(property_obj),
                "property_full_reviews_widget_id": full_review_widget_id(property_obj),
                "property_reviews_only": property_obj.hostaway_listing_id == SANA_LISTING_ID,
                "property_faq_items": FAQItem.objects.filter(
                    is_active=True,
                    property=property_obj,
                ),
                "has_visible_parking": any(
                    link.amenity.icon_key == "parking"
                    or "parking"
                    in " ".join(
                        (
                            link.amenity.name,
                            link.amenity.name_en,
                        )
                    ).casefold()
                    for link in property_obj._public_amenities
                ),
                "similar_properties": similar,
                "total_image_count": len(all_gallery_images),
                "public_location_map": _public_location_map(property_obj),
                "arrival_directions": airport_directions(property_obj),
                "nearby_config": nearby_config(property_obj),
                "breadcrumb_items": [
                    {"label": _("Properties"), "url": reverse("properties:list")},
                    {"label": property_obj.display_name, "url": ""},
                ],
                "property_structured_data": property_structured_data(property_obj),
                "breadcrumb_structured_data": {
                    "@context": "https://schema.org",
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": 1,
                            "name": _("Home"),
                            "item": self.request.build_absolute_uri(reverse("core:home")),
                        },
                        {
                            "@type": "ListItem",
                            "position": 2,
                            "name": _("Properties"),
                            "item": self.request.build_absolute_uri(reverse("properties:list")),
                        },
                        {
                            "@type": "ListItem",
                            "position": 3,
                            "name": property_obj.display_name,
                            "item": self.request.build_absolute_uri(
                                property_obj.get_absolute_url()
                            ),
                        },
                    ],
                },
            }
        )
        if property_obj.hostaway_listing_id == SANA_LISTING_ID:
            building_map, arrival, amenities = sana_guest_details()
            if context["public_location_map"] is None:
                context.update(public_location_map=building_map, arrival_directions=arrival)
            context.update(
                reviewed_amenities=amenities,
                has_visible_parking=True,
                expandable_description=True,
            )
        self.request._public_map_enabled = context["public_location_map"] is not None
        self.request._nearby_map_enabled = context["nearby_config"] is not None
        self.request._trustindex_widget_enabled = bool(property_obj.trustindex_widget_id)
        return context


class PropertyReviewListView(DetailView):
    """Render the verified full-review widget for one approved property."""

    template_name = "properties/property_review_list.html"
    context_object_name = "property"
    slug_url_kwarg = "slug"

    def get_queryset(self) -> QuerySet[Property]:
        return Property.objects.public()

    def get_context_data(self, **kwargs: object) -> dict[str, object]:
        context = super().get_context_data(**kwargs)
        widget_id = full_review_widget_id(self.object)
        if not widget_id:
            raise Http404
        self.request._trustindex_widget_enabled = True
        context.update(
            {
                "trustindex_widget_id": widget_id,
                "rating_summary": rating_summary(self.object),
                "review_language": (translation.get_language() or "ar").split("-")[0],
                "breadcrumb_items": [
                    {"label": _("Properties"), "url": reverse("properties:list")},
                    {
                        "label": self.object.display_name,
                        "url": self.object.get_absolute_url(),
                    },
                    {"label": _("Guest reviews"), "url": ""},
                ],
            }
        )
        return context


class PropertyGalleryView(ListView):
    template_name = "properties/gallery.html"
    context_object_name = "gallery_images"
    paginate_by = 12

    def dispatch(
        self,
        request: HttpRequest,
        *args: object,
        **kwargs: object,
    ) -> HttpResponse:
        try:
            self.property_obj = Property.objects.public().get(slug=kwargs["slug"])
        except Property.DoesNotExist as exc:
            raise Http404 from exc
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self) -> QuerySet[PropertyImage]:
        return _card_images().filter(property=self.property_obj)

    def get_context_data(self, **kwargs: object) -> dict[str, object]:
        context = super().get_context_data(**kwargs)
        context["property"] = self.property_obj
        return context
