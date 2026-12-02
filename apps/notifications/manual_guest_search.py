"""One explicit, bounded Hostaway search page per administrative click."""

from django.core import signing
from django.core.exceptions import ValidationError

from apps.notifications.invoice_forms import plain
from apps.notifications.services.invoice_search import stored_phone

from .manual_guest_presentation import platform_label

SALT = "manual-guest-message-search-1"


def search(client, *, query="", phone="", after_id=None):
    rows = client.invoice_search_page(after_id=after_id)
    results = []
    seen = set()
    for row in rows:
        identifier = row.get("id")
        if (
            type(identifier) is not int
            or identifier <= 0
            or identifier in seen
            or identifier == after_id
        ):
            raise ValidationError("تعذّر التحقق من صفحة نتائج البحث.")
        seen.add(identifier)
        if phone:
            match = stored_phone(row) == phone
        else:
            fields = (
                "guestName",
                "guestFirstName",
                "guestLastName",
                "channelReservationId",
                "confirmationCode",
            )
            match = any(query.casefold() in plain(row.get(key)).casefold() for key in fields)
        if match:
            results.append(
                {
                    "id": identifier,
                    "guest_name": plain(row.get("guestName"))[:160],
                    "reference": plain(
                        row.get("confirmationCode") or row.get("channelReservationId")
                    )[:100],
                    "platform": plain(row.get("channelName") or row.get("source"))[:80],
                    "platform_label": platform_label(row.get("channelName") or row.get("source")),
                    "check_in": plain(row.get("arrivalDate"))[:10],
                    "check_out": plain(row.get("departureDate"))[:10],
                }
            )
    return results, rows[-1]["id"] if len(rows) == 50 else None


def cursor_token(actor, query, phone, cursor):
    return signing.dumps(
        {"actor": actor.pk, "query": query, "phone": phone, "cursor": cursor}, salt=SALT
    )


def read_cursor(actor, token):
    if len(token) > 2048:
        raise ValidationError("أعد البحث؛ انتهت صلاحية النتائج.")
    value = signing.loads(token, salt=SALT, max_age=900)
    if (
        not isinstance(value, dict)
        or set(value) != {"actor", "query", "phone", "cursor"}
        or value["actor"] != actor.pk
        or type(value["cursor"]) is not int
        or value["cursor"] <= 0
        or not isinstance(value["query"], str)
        or len(value["query"]) > 160
        or not isinstance(value["phone"], str)
        or len(value["phone"]) > 32
        or bool(value["query"]) == bool(value["phone"])
    ):
        raise ValidationError("أعد البحث؛ تعذّر مطابقة النتائج.")
    return value
