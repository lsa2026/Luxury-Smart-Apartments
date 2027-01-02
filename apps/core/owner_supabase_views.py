"""Private read operations reached through the existing administration login."""

from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from apps.accounts.access import has_owner_google_session, is_operations_owner, normalize_email

from . import owner_supabase_reader as reader
from .models import OwnerSupabaseFavorite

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
    q = forms.CharField(max_length=reader.MAX_SEARCH_LENGTH, required=False)
    order = forms.ChoiceField(required=False)
    column = forms.ChoiceField(required=False)
    operator = forms.ChoiceField(
        choices=(("exact", "exact"), ("null", "null"), ("not_null", "not_null")), required=False
    )
    value = forms.CharField(max_length=reader.MAX_FILTER_VALUE, strip=False, required=False)
    direction = forms.ChoiceField(choices=(("asc", "asc"), ("desc", "desc")), required=False)
    page = forms.IntegerField(min_value=1, max_value=reader.MAX_PAGE, required=False)
    size = forms.TypedChoiceField(
        choices=[(size, str(size)) for size in reader.PAGE_SIZES], coerce=int, required=False
    )

    def __init__(self, *args, columns: tuple[reader.ReaderColumn, ...], **kwargs):
        super().__init__(*args, **kwargs)
        choices = [("", "")] + [(column.name, column.name) for column in columns]
        self.fields["order"].choices = choices
        self.fields["column"].choices = choices

    def column_filter(self) -> reader.RowFilter | None:
        data = self.cleaned_data
        if data["column"]:
            return reader.RowFilter(data["column"], data["operator"] or "exact", data["value"])
        return None


def _render(request: HttpRequest, context: dict, *, status: int = 200) -> HttpResponse:
    response = render(
        request,
        "admin/core/owner_supabase_reader.html",
        {"title": "استعراض قواعد بيانات Supabase", **context},
        status=status,
    )
    # Native form submissions need the same origin for Django's CSRF checks.
    response["Referrer-Policy"] = "same-origin"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return response


def _catalog_context(user, projects, project, *, readable):
    ids = set(
        OwnerSupabaseFavorite.objects.filter(owner=user).values_list("project_key", "relation_key")
    )
    relations = [
        {**item, "readable": readable, "favorite": (project["key"], item["key"]) in ids}
        for item in project["relations"]
    ]
    favorites = [
        {**item, "project_key": source["key"], "project_name": source["name"]}
        for source in projects
        for item in source["relations"]
        if (source["key"], item["key"]) in ids
    ]
    return {
        "projects": projects,
        "project": project,
        "relations": relations,
        "favorites": favorites,
    }


def _set_favorite(request, projects, project_key, table_key):
    setting = request.POST.get("favorite")
    if setting not in {"yes", "no"}:
        return HttpResponse(status=400)
    key = {"owner": request.user, "project_key": project_key, "relation_key": table_key}
    if setting == "yes":
        OwnerSupabaseFavorite.objects.get_or_create(**key)
    else:
        OwnerSupabaseFavorite.objects.filter(**key).delete()
    if request.POST.get("return_to") == "detail":
        return redirect("owner_supabase_relation", project_key=project_key, table_key=table_key)
    requested_project = request.POST.get("return_project")
    if not any(project["key"] == requested_project for project in projects):
        requested_project = project_key
    return redirect(
        f"{reverse('owner_supabase_reader')}?{urlencode({'project': requested_project})}"
    )


def _row_tools(intent, project_key, table_key, columns, form):
    if intent == "stats":
        return JsonResponse(
            reader.row_counts(
                project_key,
                table_key,
                columns,
                query=form.cleaned_data["q"],
                column_filter=form.column_filter(),
            )
        )
    column = form.cleaned_data["column"]
    if not column:
        return JsonResponse({"unavailable": True}, status=400)
    try:
        return JsonResponse(reader.distinct_values(project_key, table_key, columns, column))
    except reader.ReaderUnavailable:
        return JsonResponse({"unavailable": True}, status=503)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
@csrf_protect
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

    filters = request.GET
    intent = "browse"
    if request.method == "POST":
        intent = request.POST.get("intent", "")
        if not table_key or intent not in {"browse", "favorite", "stats", "values"}:
            return HttpResponseNotAllowed(["GET", "HEAD"])
        # Search terms and filter values stay out of request URLs and access logs.
        filters = request.POST
    public_filters = {"project", "order", "direction", "page", "size"}
    extra = {
        "browse": {"q", "column", "operator", "value", "clear"},
        "stats": {"q", "column", "operator", "value"},
        "values": {"column"},
        "favorite": {"favorite", "return_to", "return_project"},
    }
    if set(request.GET).difference(public_filters) or set(filters).difference(
        public_filters | extra[intent] | {"intent", "csrfmiddlewaretoken"}
    ):
        return _render(request, {"invalid_request": True}, status=400)
    try:
        projects = reader.catalog()
    except reader.ReaderUnavailable:
        return _render(request, {"unavailable": True}, status=503)
    project_key = project_key or request.GET.get("project", projects[0]["key"])
    project = next((item for item in projects if item["key"] == project_key), None)
    if project is None:
        raise Http404
    entry = next((item for item in project["relations"] if item["key"] == table_key), None)
    if table_key and entry is None:
        raise Http404
    if intent == "favorite":
        return _set_favorite(request, projects, project_key, table_key)

    readable = reader.reader_configured(project_key)
    metadata_only = request.method == "HEAD" or not readable
    json_intent = intent in {"stats", "values"}
    if json_intent and metadata_only:
        return JsonResponse({"unavailable": True}, status=503)
    if not json_intent:
        context = _catalog_context(request.user, projects, project, readable=readable)
        if not table_key:
            return _render(request, context)
        context["selected"] = next(
            item for item in context["relations"] if item["key"] == table_key
        )
        if metadata_only:
            return _render(request, {**context, "rows_disabled": not readable})

    try:
        columns = reader.columns(project_key, table_key)
    except reader.ReaderUnavailable:
        if json_intent:
            return JsonResponse({"unavailable": True}, status=503)
        return _render(request, {**context, "unavailable": True}, status=503)
    if filters.get("clear") == "1":
        filters = filters.copy()
        for key in ("q", "column", "operator", "value", "page"):
            filters.pop(key, None)
    form = RowSearch(filters, columns=columns)
    if json_intent:
        if not form.is_valid():
            return JsonResponse({"unavailable": True}, status=400)
        return _row_tools(intent, project_key, table_key, columns, form)

    context.update(columns=columns, page_sizes=reader.PAGE_SIZES)
    if not form.is_valid():
        return _render(request, {**context, "invalid_request": True}, status=400)
    params = form.cleaned_data
    column_filter = form.column_filter()
    page = params["page"] or 1
    page_size = params["size"] or reader.PAGE_SIZES[0]
    context.update(
        row_query=params["q"],
        filter_column=params["column"],
        filter_operator=params["operator"] or "exact",
        filter_value=params["value"],
        has_filters=bool(params["q"] or column_filter),
        order=params["order"],
        direction=params["direction"],
        page=page,
        page_size=page_size,
        previous_page=page - 1,
        next_page=page + 1,
    )
    try:
        result = reader.read_page(
            project_key,
            table_key,
            columns,
            query=params["q"],
            sort=params["order"],
            descending=params["direction"] == "desc",
            page=page,
            page_size=page_size,
            column_filter=column_filter,
        )
    except reader.ReaderPageTooLarge:
        return _render(request, {**context, "page_too_large": True}, status=422)
    except reader.ReaderUnavailable:
        return _render(request, {**context, "unavailable": True}, status=503)
    return _render(request, {**context, "result": result})
