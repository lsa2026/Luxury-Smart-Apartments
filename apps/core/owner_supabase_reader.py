"""Read paginated, reviewed Supabase projections through a constrained role."""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import psycopg
from django.conf import settings
from psycopg import sql

PAGE_SIZE = 25
MAX_PAGE = 40
_CA_CERT = Path(__file__).parent / "register_assets" / "supabase-root-ca.crt"
_CATALOG_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")


class ReaderUnavailable(Exception):
    """The private source is unavailable or did not satisfy its contract."""


@dataclass(frozen=True)
class ReaderSource:
    host: str
    principal: str


@dataclass(frozen=True)
class ReaderColumn:
    name: str
    kind: str
    searchable: bool = False
    sortable: bool = False
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReaderRelation:
    key: str
    project: str
    label: str
    schema: str
    name: str
    source: ReaderSource
    columns: tuple[ReaderColumn, ...]
    default_order: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ReaderPage:
    rows: tuple[tuple[str | None, ...], ...]
    has_next: bool


# The reviewed S02 contract is stored outside the public repository.
REVIEWED_RELATIONS: tuple[ReaderRelation, ...] = ()
S02_CATALOG_ENTRY = ("messages", "s02-reminders")
# Project 42 proved inherited PostgreSQL privileges outside the reviewed projection.
LIVE_ROWS_APPROVED = False


def catalog() -> tuple[dict, ...]:
    return _decode_catalog(settings.OWNER_SUPABASE_READER_CATALOG)


@lru_cache(maxsize=1)
def _decode_catalog(payload: str) -> tuple[dict, ...]:
    if not payload or len(payload) > 96_000:
        raise ReaderUnavailable
    try:
        snapshot = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
    except (ValueError, binascii.Error) as exc:
        raise ReaderUnavailable from exc

    if type(snapshot) is not list or not 1 <= len(snapshot) <= 8:
        raise ReaderUnavailable
    projects = []
    project_keys = set()
    for project in snapshot:
        if type(project) is not list or len(project) != 4:
            raise ReaderUnavailable
        key, name, active, entries = project
        if (
            not isinstance(key, str)
            or not _CATALOG_IDENTIFIER.fullmatch(key)
            or key in project_keys
            or not isinstance(name, str)
            or not 1 <= len(name) <= 80
            or not name.isprintable()
            or type(active) is not bool
            or type(entries) is not list
            or len(entries) > 500
            or (not active and entries)
        ):
            raise ReaderUnavailable
        project_keys.add(key)
        relations = []
        relation_keys = set()
        for entry in entries:
            if (
                type(entry) is not list
                or len(entry) != 4
                or any(
                    not isinstance(value, str) or not _CATALOG_IDENTIFIER.fullmatch(value)
                    for value in entry
                )
            ):
                raise ReaderUnavailable
            relation_key, schema, relation_name, kind = entry
            if relation_key in relation_keys or kind not in ("r", "p", "v", "m", "f"):
                raise ReaderUnavailable
            relation_keys.add(relation_key)
            relations.append(
                {"key": relation_key, "schema": schema, "name": relation_name, "kind": kind}
            )
        projects.append({"key": key, "name": name, "active": active, "relations": relations})
    return tuple(projects)


def reader_configured() -> bool:
    return bool(
        settings.OWNER_SUPABASE_READER_ENABLED
        and LIVE_ROWS_APPROVED
        and settings.OWNER_SUPABASE_READER_PASSWORD
        and REVIEWED_RELATIONS
    )


def searchable_values(relation: ReaderRelation) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                choice
                for column in relation.columns
                if column.searchable
                for choice in column.choices
            }
        )
    )


def _row_statement(
    relation: ReaderRelation,
    query: str,
    sort: str,
    descending: bool,
    page: int,
):
    columns = {column.name: column for column in relation.columns}
    order = columns.get(sort)
    search_columns = [
        column.name for column in relation.columns if column.searchable and query in column.choices
    ]
    if (
        relation not in REVIEWED_RELATIONS
        or (sort and (order is None or not order.sortable))
        or (query and not search_columns)
        or type(page) is not int
        or not 1 <= page <= MAX_PAGE
    ):
        raise ReaderUnavailable

    params: list[str | int] = []
    where = sql.SQL("")
    if query:
        conditions = [sql.SQL("{} = %s").format(sql.Identifier(name)) for name in search_columns]
        where = sql.SQL(" WHERE ") + sql.SQL(" OR ").join(conditions)
        params.extend(query for _ in conditions)
    ordered = relation.default_order
    if sort:
        ordered = ((sort, "desc" if descending else "asc"),) + tuple(
            item for item in ordered if item[0] != sort
        )
    order_by = sql.SQL(", ").join(
        sql.SQL("{} {}").format(
            sql.Identifier(name), sql.SQL("DESC") if direction == "desc" else sql.SQL("ASC")
        )
        for name, direction in ordered
    )
    params.extend((PAGE_SIZE + 1, (page - 1) * PAGE_SIZE))
    statement = sql.SQL("SELECT {} FROM {}{} ORDER BY {} LIMIT %s OFFSET %s").format(
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.Identifier(relation.schema, relation.name),
        where,
        order_by,
    )
    return statement, tuple(params)


def _display_value(column: ReaderColumn, value: object) -> str | None:
    if column.kind == "timestamp" and type(value) is datetime and value.utcoffset() is not None:
        return value.isoformat()
    if column.kind == "choice" and type(value) is str and value in column.choices:
        return value
    raise ReaderUnavailable


def read_page(
    relation: ReaderRelation,
    *,
    query: str,
    sort: str,
    descending: bool,
    page: int,
) -> ReaderPage:
    if not reader_configured():
        raise ReaderUnavailable
    statement, params = _row_statement(relation, query, sort, descending, page)

    try:
        with psycopg.connect(
            host=relation.source.host,
            port=5432,
            dbname="postgres",
            user=relation.source.principal,
            password=settings.OWNER_SUPABASE_READER_PASSWORD,
            sslmode="verify-full",
            sslrootcert=str(_CA_CERT),
            connect_timeout=3,
            options="-c search_path=pg_catalog",
        ) as connection:
            connection.read_only = True
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '2000ms'")
                cursor.execute(
                    "SELECT current_user, session_user, "
                    "pg_catalog.current_setting('transaction_read_only')"
                )
                identity = cursor.fetchone()
                expected_role = relation.source.principal.partition(".")[0]
                if identity != (expected_role, expected_role, "on"):
                    raise ReaderUnavailable
                cursor.execute(statement, params)
                rows = cursor.fetchmany(PAGE_SIZE + 1)
    except psycopg.Error:
        raise ReaderUnavailable from None

    if any(len(row) != len(relation.columns) for row in rows):
        raise ReaderUnavailable
    display_rows = tuple(
        tuple(
            _display_value(column, value)
            for column, value in zip(relation.columns, row, strict=True)
        )
        for row in rows[:PAGE_SIZE]
    )
    return ReaderPage(display_rows, page < MAX_PAGE and len(rows) > PAGE_SIZE)
