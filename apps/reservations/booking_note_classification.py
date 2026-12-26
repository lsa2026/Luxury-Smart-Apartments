"""Administrative tags in Hostaway, separate from live stay and extension ownership."""

import re

from django.core.exceptions import ValidationError

from apps.core.booking_guest_kind import GUEST_KIND_NOTE_PATTERN, AdminGuestKind
from apps.integrations.hostaway.reservation_validators import extension_note_reference

from .stay_extension_models import StayExtension

STAY_CHOICES = (("MORNING", "صباحي"), ("DAY", "نهاري"), ("OVERNIGHT", "عادي بالليالي"))
EXTENSION_CHOICES = (("YES", "تمديد حجز قائم"), ("NO", "حجز مستقل"))
PATTERNS = {
    "guest_kind": ("GUEST01:", GUEST_KIND_NOTE_PATTERN),
    "stay_type": ("LSA01:STAY:", r"LSA01:STAY:(?:MORNING|DAY|OVERNIGHT)"),
    "extension_type": ("LSA01:EXTENSION:", r"LSA01:EXTENSION:(?:NONE|[1-9][0-9]{0,18})"),
}
STAY_MARKERS = {
    "MorningStay ": "MORNING",
    "DU08:": "DAY",
}
STAY_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:;|\r?\n|$)"
PRESERVED_STAY_FIELDS = (
    "checkInTime",
    "checkOutTime",
    "totalPrice",
    "currency",
    "source",
    "provider",
    "reservationDate",
    "channelReservationId",
)


def _owned_lines(note, field):
    prefix, pattern = PATTERNS[field]
    candidates = [line for line in note.splitlines() if line.startswith(prefix)]
    if len(candidates) > 1 or (candidates and not re.fullmatch(pattern, candidates[0])):
        return "", True
    return (candidates[0][len(prefix) :] if candidates else ""), False


def current_classification(row):
    note = row.get("hostNote")
    readable = "hostNote" in row and (note is None or isinstance(note, str))
    note = note if isinstance(note, str) else ""
    fields = {key: _owned_lines(note, key) for key in PATTERNS}
    kind = fields["stay_type"][0]
    kind_conflict = fields["stay_type"][1]
    if not kind and not kind_conflict:
        sources = {str(row.get(key) or "").casefold() for key in ("source", "provider")}
        evidence = set()
        if "lsa_morningstay" in sources:
            evidence.add("MORNING")
        if "lsa_dayuse" in sources:
            evidence.add("DAY")
        for prefix, candidate in STAY_MARKERS.items():
            if note.startswith(prefix):
                if re.match(re.escape(prefix) + STAY_UUID, note):
                    evidence.add(candidate)
                else:
                    kind_conflict = True
        if sources & {"luxurysmartapartments"} and not evidence:
            evidence.add("OVERNIGHT")
        kind_conflict = kind_conflict or len(evidence) > 1
        kind = next(iter(evidence)) if evidence and not kind_conflict else ""
    extension, extension_conflict = fields["extension_type"]
    parent = extension if extension and extension != "NONE" else ""
    extension_type = "YES" if parent else "NO" if extension == "NONE" else ""
    if not extension and not extension_conflict:
        marker = extension_note_reference(note)
        if marker:
            extension_type = "YES"
            parent = str(
                StayExtension.objects.filter(
                    pk=marker, reservation__hostaway_reservation_id=row["id"]
                )
                .values_list("previous_hostaway_reservation_id", flat=True)
                .first()
                or ""
            )
        elif note.startswith("EXT01:"):
            extension_conflict = True
    return {
        "readable": readable,
        "guest_kind": fields["guest_kind"][0],
        "stay_type": kind,
        "extension_type": extension_type,
        "extension_parent": parent,
        "conflict": fields["guest_kind"][1] or kind_conflict or extension_conflict,
    }


def _set_line(note, field, value):
    prefix, pattern = PATTERNS[field]
    if _owned_lines(note, field)[1]:
        raise ValidationError(
            "توجد علامات متعارضة في Host note. راجع الملاحظة قبل تعديل هذا التصنيف."
        )
    marker = prefix + value
    chunks = note.splitlines(keepends=True)
    for i, original in enumerate(chunks):
        first_line = original.splitlines()[0]
        if re.fullmatch(pattern, first_line):
            chunks[i] = marker + original[len(first_line) :]
            return "".join(chunks)
    separator = "\n" if note and not note.endswith(("\n", "\r")) else ""
    return note + separator + marker


def proposed_note(data, row, baseline, read_parent):
    proposed = {}
    for key, allowed in (
        ("guest_kind", AdminGuestKind.values),
        ("stay_type", dict(STAY_CHOICES)),
        ("extension_type", dict(EXTENSION_CHOICES)),
    ):
        value = data.get(key, "")
        if value and value not in allowed:
            raise ValidationError("اختيار تصنيف الحجز غير صالح.")
        if value and value != baseline[key]:
            proposed[key] = value
    parent = data.get("extension_parent", "").strip()
    if data.get("extension_type") == "YES" and parent != baseline["extension_parent"]:
        proposed["extension_type"] = "YES"
    if not proposed:
        return None
    if "hostNote" not in row or (
        row["hostNote"] is not None and not isinstance(row["hostNote"], str)
    ):
        raise ValidationError("ملاحظة Hostaway غير متاحة للتحقق.")
    if proposed.get("extension_type") == "YES":
        if not re.fullmatch(r"[1-9][0-9]{0,18}", parent) or int(parent) >= 2**63:
            raise ValidationError("اختر رقم حجز Hostaway الأصلي للتمديد.")
        if str(row["id"]) == parent:
            raise ValidationError("اختر حجزًا أصليًا مختلفًا.")
        original = read_parent(int(parent))
        if (
            original.get("listingMapId") != row.get("listingMapId")
            or original.get("departureDate") != row.get("arrivalDate")
            or str(original.get("status", "")).casefold()
            not in {"new", "modified", "confirmed", "checkedin", "checkedout", "completed"}
        ):
            raise ValidationError("يلزم حجز أصلي للعقار نفسه ينتهي في يوم بدء هذا الحجز.")
        proposed["extension_type"] = parent
    elif proposed.get("extension_type") == "NO":
        proposed["extension_type"] = "NONE"
    note = row["hostNote"] or ""
    for key, value in proposed.items():
        note = _set_line(note, key, value)
    return note
