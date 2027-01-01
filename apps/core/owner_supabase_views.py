"""Private read operations reached through the existing administration login."""

from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from apps.accounts.access import has_owner_google_session, is_operations_owner, normalize_email

from . import owner_supabase_reader as reader

OWNER_EMAIL = "saeed@luxurysmartapartments.com"


def can_see_supabase_reader(user: object) -> bool:
    return bool(
        settings.GOOGLE_SIGN_IN_ENABLED
        and settings.OWNER_SUPABASE_READER_ENABLED
        and settings.OPERATIONS_OWNER_EMAIL == OWNER_EMAIL
        and normalize_email(getattr(user, "email", "")) == OWNER_EMAIL
        and is_operations_owner(user)
    )


class RowSearch(forms.Form):
    q = forms.ChoiceField(required=False)
    order = forms.ChoiceField(required=False)
    direction = forms.ChoiceField(choices=(("asc", "asc"), ("desc", "desc")), required=False)
    page = forms.IntegerField(min_value=1, max_value=reader.MAX_PAGE, required=False)

    def __init__(self, *args, relation: reader.ReaderRelation, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["order"].choices = [("", "")] + [
            (column.name, column.name) for column in relation.columns if column.sortable
        ]
        self.fields["q"].choices = [("", "")] + [
            (value, value) for value in reader.searchable_values(relation)
        ]


def _render(request: HttpRequest, context: dict, *, status: int = 200) -> HttpResponse:
    response = render(
        request,
        "admin/core/owner_supabase_reader.html",
        {"title": "استعراض قواعد بيانات Supabase", **context},
        status=status,
    )
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return response


@never_cache
@require_safe
def owner_supabase_reader(
    request: HttpRequest, project_key: str = "", table_key: str = ""
) -> HttpResponse:
    if not settings.OWNER_SUPABASE_READER_ENABLED:
        raise Http404
    if not request.user.is_authenticated:
        return redirect_to_login(request.path, reverse("admin:login"))
    if not can_see_supabase_reader(request.user):
        raise PermissionDenied
    if not has_owner_google_session(request):
        login_query = urlencode(
            {"process": "login", "auth_params": "prompt=select_account", "next": request.path}
        )
        google_login = f"{reverse('google_login')}?{login_query}"
        return _render(request, {"google_login": google_login}, status=403)

    if set(request.GET).difference({"project", "q", "order", "direction", "page"}):
        return _render(request, {"invalid_request": True}, status=400)
    try:
        projects = reader.catalog()
    except reader.ReaderUnavailable:
        return _render(request, {"unavailable": True}, status=503)
    project_key = project_key or request.GET.get("project", projects[0]["key"])
    project = next((item for item in projects if item["key"] == project_key), None)
    if project is None:
        raise Http404
    allowed = {item.key: item for item in reader.REVIEWED_RELATIONS if item.project == project_key}
    metadata = [
        {
            **item,
            "label": allowed[item["key"]].label if item["key"] in allowed else "",
            "readable": item["key"] in allowed,
            "awaiting_reader": (project_key, item["key"]) == reader.S02_CATALOG_ENTRY,
        }
        for item in project["relations"]
    ]
    context: dict = {"projects": projects, "project": project, "relations": metadata}
    if not table_key:
        return _render(request, context)
    entry = next((item for item in metadata if item["key"] == table_key), None)
    if entry is None:
        raise Http404
    context["selected"] = entry
    relation = allowed.get(table_key)
    if relation is None:
        return _render(request, {**context, "rows_disabled": entry["awaiting_reader"]})

    if not reader.reader_configured():
        return _render(request, {**context, "rows_disabled": True})

    context.update(
        selected=entry, columns=relation.columns, search_choices=reader.searchable_values(relation)
    )
    if request.method == "HEAD":
        return _render(request, context)
    form = RowSearch(request.GET, relation=relation)
    if not form.is_valid():
        return _render(request, {**context, "invalid_request": True}, status=400)
    params = form.cleaned_data
    page = params["page"] or 1

    try:
        result = reader.read_page(
            relation,
            query=params["q"],
            sort=params["order"],
            descending=params["direction"] == "desc",
            page=page,
        )
    except reader.ReaderUnavailable:
        return _render(request, {**context, "unavailable": True}, status=503)

    context.update(
        row_query=params["q"],
        order=params["order"],
        direction=params["direction"],
        page=page,
        previous_page=page - 1,
        next_page=page + 1,
        result=result,
    )
    return _render(request, context)
