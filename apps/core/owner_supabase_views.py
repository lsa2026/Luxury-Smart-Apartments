"""Private read operations reached through the existing administration login."""

from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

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
    q = forms.CharField(max_length=reader.MAX_SEARCH_LENGTH, required=False)
    order = forms.ChoiceField(required=False)
    direction = forms.ChoiceField(choices=(("asc", "asc"), ("desc", "desc")), required=False)
    page = forms.IntegerField(min_value=1, max_value=reader.MAX_PAGE, required=False)
    size = forms.TypedChoiceField(
        choices=[(size, str(size)) for size in reader.PAGE_SIZES], coerce=int, required=False
    )

    def __init__(self, *args, columns: tuple[reader.ReaderColumn, ...], **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["order"].choices = [("", "")] + [
            (column.name, column.name) for column in columns
        ]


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
    if request.method == "POST":
        if not table_key or request.POST.get("intent") != "browse":
            return HttpResponseNotAllowed(["GET", "HEAD"])
        # Search terms stay out of request URLs and access logs.
        filters = request.POST
    public_filters = {"project", "order", "direction", "page", "size"}
    if set(request.GET).difference(public_filters) or set(filters).difference(
        public_filters | {"q", "intent", "csrfmiddlewaretoken"}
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
    readable = reader.reader_configured(project_key)
    relations = [{**item, "readable": readable} for item in project["relations"]]
    context: dict = {"projects": projects, "project": project, "relations": relations}
    if not table_key:
        return _render(request, context)

    entry = next((item for item in relations if item["key"] == table_key), None)
    if entry is None:
        raise Http404
    context["selected"] = entry
    if not readable or request.method == "HEAD":
        return _render(request, {**context, "rows_disabled": not readable})

    try:
        columns = reader.columns(project_key, table_key)
    except reader.ReaderUnavailable:
        return _render(request, {**context, "unavailable": True}, status=503)
    context.update(columns=columns, page_sizes=reader.PAGE_SIZES)
    form = RowSearch(filters, columns=columns)
    if not form.is_valid():
        return _render(request, {**context, "invalid_request": True}, status=400)
    params = form.cleaned_data
    page = params["page"] or 1
    page_size = params["size"] or reader.PAGE_SIZES[0]
    context.update(
        row_query=params["q"],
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
        )
    except reader.ReaderPageTooLarge:
        return _render(request, {**context, "page_too_large": True}, status=422)
    except reader.ReaderUnavailable:
        return _render(request, {**context, "unavailable": True}, status=503)
    return _render(request, {**context, "result": result})
