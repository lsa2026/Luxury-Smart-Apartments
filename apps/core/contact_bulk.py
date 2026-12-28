"""Explicit, owner-only bulk inbox changes; never send email or generate text."""

import hashlib

from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.notifications.services.audit import record_audit

from .models import ContactMessage

SELECTION_SALT = "contact-bulk-selection.v1"
DELETE_SALT = "contact-bulk-delete.v1"
ACTIONS = {"read": "read", "unread": "new", "delete": None}


def selection_token(user, params, maximum_pk):
    return signing.dumps(
        {"user": user.pk, "filters": _filters(params), "maximum_pk": maximum_pk},
        salt=SELECTION_SALT,
        compress=True,
    )


def _filters(params):
    return {key: params[key] for key in ("q", "status") if key in params}


def _targets(request, params, rows):
    token = request.POST.get("selection_token", "")
    try:
        data = signing.loads(token, salt=SELECTION_SALT, max_age=1800)
        if (
            data["user"] != request.user.pk
            or data["filters"] != _filters(params)
            or type(data["maximum_pk"]) is not int
            or data["maximum_pk"] < 0
        ):
            raise ValueError
        rows = rows.filter(pk__lte=data["maximum_pk"])
        scope = request.POST.get("scope", "")
        selected = []
        if scope == "selected":
            raw = request.POST.getlist("selected")
            if not raw or any(not v.isascii() or not v.isdecimal() or len(v) > 18 for v in raw):
                raise ValueError
            selected = sorted({int(v) for v in raw})
            rows = rows.filter(pk__in=selected)
        elif scope != "all":
            raise ValueError
        return rows, scope, selected, token
    except (signing.BadSignature, KeyError, TypeError, ValueError) as exc:
        raise ValidationError(
            "حدد الرسائل من القائمة الحالية؛ أعد فتحها إذا انتهت صلاحيتها."
        ) from exc


def _digest(values):
    return hashlib.sha256(",".join(str(value) for value in values).encode("ascii")).hexdigest()


def handle_bulk(request, model_admin, params, rows, context):
    action = request.POST.get("action", "")
    if action not in ACTIONS:
        messages.error(request, "اختر إجراءً صحيحًا للرسائل المحددة.")
        return redirect(context["inbox_url"])
    allowed = (
        bool(model_admin and model_admin.has_delete_permission(request))
        if action == "delete"
        else model_admin is None or model_admin.has_change_permission(request)
    )
    if not allowed:
        raise PermissionDenied
    try:
        targets, scope, selected, token = _targets(request, params, rows)
        with transaction.atomic():
            identities = list(
                targets.select_for_update().order_by("pk").values_list("pk", flat=True)
            )
            if not identities or (scope == "selected" and identities != selected):
                raise ValidationError(
                    "لم تعد الرسائل المحددة ضمن هذا العرض. حدّث القائمة وأعد التحديد."
                )
            membership = _digest(identities)
            if action == "delete":
                expected = {
                    "selection": hashlib.sha256(token.encode()).hexdigest(),
                    "scope": scope,
                    "members": membership,
                }
                confirmed = False
                confirmation = request.POST.get("delete_confirmation", "")
                if confirmation:
                    try:
                        confirmed = (
                            signing.loads(confirmation, salt=DELETE_SALT, max_age=600) == expected
                        )
                    except signing.BadSignature:
                        pass
                if not confirmed:
                    if confirmation:
                        messages.warning(
                            request, "تغيّرت الرسائل أو انتهت مهلة التأكيد؛ راجع العدد مجددًا."
                        )
                    return render(
                        request,
                        "admin/core/contact_bulk_confirm.html",
                        {
                            **context,
                            "title": "تأكيد حذف رسائل التواصل",
                            "target_count": len(identities),
                            "scope": scope,
                            "selected": selected,
                            "selection_token": token,
                            "delete_confirmation": signing.dumps(expected, salt=DELETE_SALT),
                        },
                    )
                ContactMessage.objects.filter(pk__in=identities).delete()
            else:
                ContactMessage.objects.filter(pk__in=identities).update(
                    status=ACTIONS[action], updated_at=timezone.now()
                )
            record_audit(
                request=request,
                action=f"contact.bulk_{action}",
                object_type="ContactMessage",
                object_reference=membership,
                summary="The operator applied a bulk contact inbox action.",
                metadata={"count": len(identities), "status": ACTIONS[action], "source": scope},
            )
        verb = {"read": "تحويلها إلى مقروءة", "unread": "تحويلها إلى غير مقروءة", "delete": "حذفها"}
        messages.success(request, f"تم {verb[action]}: {len(identities)} رسالة.")
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect(context["inbox_url"])
