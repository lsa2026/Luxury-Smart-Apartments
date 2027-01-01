"""Reviewed guest-facing details for the Sana Al Hamra listing."""

from urllib.parse import urlencode

from django.utils import translation
from django.utils.formats import number_format
from django.utils.translation import gettext as _

LISTING_ID = 674105
LATITUDE = "24.7760778"
LONGITUDE = "46.7655816"
AIRPORT_ORIGIN = "Terminal 5, King Khalid International Airport, Riyadh"
GOOGLE_MAPS = "https://www.google.com/maps"

# The property team verified these facilities against the photos and unit inventory.
_CONTENT = {
    "ar": (
        "موقع المبنى · شارع المصانع، حي الحمراء، الرياض ١٣٢١٧",
        "الوصول من مطار الملك خالد الدولي (الصالة ٥)",
        (
            "واي فاي للضيوف",
            "شاشتا تلفزيون في الصالة والمجلس",
            "تكييف ذكي يدعم Apple HomeKit",
            "قفل إلكتروني للباب",
            "مصعد ومواقف مجانية في الخارج وتحت الأرض",
            "مطبخ مجهّز بموقد وفرن وميكروويف وثلاجة وفريزر",
            "جهاز قهوة وغلاية كهربائية وأدوات طهي ومائدة",
            "غسالة ملابس ونشّافة ومكواة وطاولة كي",
            "مناشف ومفارش أسرّة إضافية ومستلزمات تنظيف",
            "حمّامان بدُشّ ودورة مياه مستقلة للضيوف",
        ),
    ),
    "en": (
        "Building location · Al Masani Street, Al Hamra, Riyadh 13217",
        "Arriving from King Khalid International Airport (Terminal 5)",
        (
            "Guest Wi-Fi",
            "Two TVs, in the living room and the separate sitting room",
            "Smart air conditioning with Apple HomeKit",
            "Electronic door lock",
            "Elevator and free surface and underground parking",
            "Equipped kitchen with stovetop, oven, microwave, refrigerator and freezer",
            "Coffee machine, electric kettle, cookware and tableware",
            "Washer, dryer, iron and ironing board",
            "Towels, extra bed linen and cleaning supplies",
            "Two bathrooms with showers and a separate guest toilet",
        ),
    ),
    "fr": (
        "Emplacement de l’immeuble · rue Al Masani, Al Hamra, Riyad 13217",
        "Depuis l’aéroport international du roi Khaled (terminal 5)",
        (
            "Wi-Fi pour les voyageurs",
            "Deux téléviseurs, dans le séjour et le salon indépendant",
            "Climatisation connectée compatible avec Apple HomeKit",
            "Serrure électronique",
            "Ascenseur et stationnement gratuit en extérieur et en sous-sol",
            "Cuisine équipée avec plaque de cuisson, four, micro-ondes, "
            "réfrigérateur et congélateur",
            "Machine à café, bouilloire électrique, ustensiles et vaisselle",
            "Lave-linge, sèche-linge, fer et planche à repasser",
            "Serviettes, linge de lit supplémentaire et produits de nettoyage",
            "Deux salles d’eau avec douche et des toilettes séparées pour les invités",
        ),
    ),
}


def guest_details() -> tuple[dict[str, str], dict[str, str], tuple[str, ...]]:
    """Use the verified building pin independently of Google Business profiles."""
    language = (translation.get_language() or "en").split("-")[0]
    address, heading, amenities = _CONTENT.get(language, _CONTENT["en"])
    coordinates = f"{LATITUDE},{LONGITUDE}"
    directions = {
        "api": 1,
        "destination": coordinates,
        "travelmode": "driving",
    }
    location = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "external_url": f"{GOOGLE_MAPS}/search/?" + urlencode({"api": 1, "query": coordinates}),
        "building_address": address,
    }
    arrival = {
        "airport_url": f"{GOOGLE_MAPS}/dir/?" + urlencode({**directions, "origin": AIRPORT_ORIGIN}),
        "other_origin_url": f"{GOOGLE_MAPS}/dir/?" + urlencode(directions),
        "nearby_url": f"{GOOGLE_MAPS}/search/?"
        + urlencode(
            {"api": 1, "query": "restaurants and cafés near Al Masani Street, Al Hamra, Riyadh"}
        ),
        "airport_heading": heading,
        "estimate": _("About %(distance)s km · Around %(duration)s minutes by car")
        % {"distance": number_format(28.8), "duration": 25},
    }
    return location, arrival, amenities
