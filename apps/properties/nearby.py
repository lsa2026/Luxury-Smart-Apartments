"""Opt-in, browser-only discovery; never call Google while rendering a page."""

from math import isfinite

from django.conf import settings
from django.utils.translation import get_language

from .directions import verified_airport_route
from .models import Property
from .sana import LATITUDE, LISTING_ID, LONGITUDE


def nearby_config(property_obj: Property) -> dict[str, object] | None:
    if not settings.GOOGLE_NEARBY_ENABLED or not settings.GOOGLE_MAPS_BROWSER_API_KEY:
        return None
    if verified_airport_route(property_obj) is not None:
        latitude = float(property_obj.public_location_latitude)
        longitude = float(property_obj.public_location_longitude)
    elif property_obj.hostaway_listing_id == LISTING_ID and not property_obj.google_maps_cid:
        # Sana's reviewed building pin is also the centre of the visitor map.
        latitude, longitude = float(LATITUDE), float(LONGITUDE)
    else:
        return None
    if not (
        isfinite(latitude)
        and isfinite(longitude)
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
    ):
        return None
    language = (get_language() or "en").split("-")[0]
    return {
        "key": settings.GOOGLE_MAPS_BROWSER_API_KEY,
        "mapId": settings.GOOGLE_NEARBY_MAP_ID,
        "center": {"lat": latitude, "lng": longitude},
        "language": language if language in {"ar", "en", "fr"} else "en",
        "region": "MA" if property_obj.hostaway_listing_id == 511786 else "SA",
    }
