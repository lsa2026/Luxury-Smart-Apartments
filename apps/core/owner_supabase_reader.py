"""Read the owner's catalog through the scoped Supabase Management API."""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from functools import lru_cache

import httpx
from django.conf import settings
from psycopg import sql

PAGE_SIZES = (100, 200, 25, 10, 1)
MAX_PAGE = 2_147_483_647
MAX_SEARCH_LENGTH = 100
MAX_FILTER_VALUE = 512
DISTINCT_LIMIT = 50
COUNT_LIMIT = 50_000
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_CATALOG_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PROJECT_REF = re.compile(r"[a-z0-9]{20}")
_SCOPED_TOKEN = re.compile(r"sbp_fc[A-Za-z0-9_.-]{20,400}")


class ReaderUnavailable(Exception):
    """The source is unavailable or did not satisfy the read-only contract."""


class ReaderPageTooLarge(ReaderUnavailable):
    """The requested page exceeds the response budget."""


@dataclass(frozen=True)
class ReaderColumn:
    name: str
    kind: str
    primary_key: bool
    native_sort: bool


@dataclass(frozen=True)
class RowFilter:
    column: str
    operator: str
    value: str


@dataclass(frozen=True)
class ReaderPage:
    rows: tuple[tuple[str | None, ...], ...]
    has_next: bool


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


def _project_refs() -> dict[str, str]:
    try:
        refs = json.loads(settings.OWNER_SUPABASE_READER_PROJECTS)
    except ValueError:
        return {}
    if not isinstance(refs, dict) or any(
        not _CATALOG_IDENTIFIER.fullmatch(key)
        or not isinstance(ref, str)
        or not _PROJECT_REF.fullmatch(ref)
        for key, ref in refs.items()
    ):
        return {}
    return refs


def reader_configured(project_key: str) -> bool:
    return bool(
        settings.OWNER_SUPABASE_READER_ENABLED
        and _SCOPED_TOKEN.fullmatch(settings.OWNER_SUPABASE_READER_MANAGEMENT_TOKEN)
        and project_key in _project_refs()
    )


def _relation(project_key: str, relation_key: str) -> dict:
    project = next(
        (entry for entry in catalog() if entry["active"] and entry["key"] == project_key), None
    )
    if project is not None:
        for relation in project["relations"]:
            if relation["key"] == relation_key:
                return relation
    raise ReaderUnavailable


def _query(project_key: str, statement: str, parameters: list, *, timeout: float = 12.0) -> list:
    if not reader_configured(project_key):
        raise ReaderUnavailable
    project_ref = _project_refs()[project_key]
    # Each response attests its own provider role and transaction, including an empty page.
    envelope = f"""
        WITH reader_guard AS MATERIALIZED (
            SELECT current_user::text AS source_role,
                   pg_catalog.current_setting('transaction_read_only') AS transaction_mode
        )
        SELECT source_role, transaction_mode,
               CASE WHEN source_role = 'supabase_read_only_user' AND transaction_mode = 'on'
                    THEN (SELECT pg_catalog.json_agg(record) FROM ({statement}) AS record)
               END AS records
        FROM reader_guard
    """
    try:
        with (
            httpx.Client(
                timeout=httpx.Timeout(timeout, connect=3.0),
                follow_redirects=False,
                trust_env=False,
            ) as client,
            client.stream(
                "POST",
                f"https://api.supabase.com/v1/projects/{project_ref}/database/query/read-only",
                headers={
                    "Authorization": f"Bearer {settings.OWNER_SUPABASE_READER_MANAGEMENT_TOKEN}",
                    "Accept-Encoding": "identity",
                },
                json={"query": envelope, "parameters": parameters},
            ) as response,
        ):
            response.raise_for_status()
            payload = bytearray()
            for chunk in response.iter_bytes(chunk_size=65_536):
                if len(payload) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise ReaderPageTooLarge
                payload.extend(chunk)
            result = json.loads(payload)
    except (httpx.HTTPError, ValueError, TypeError):
        raise ReaderUnavailable from None

    if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
        raise ReaderUnavailable
    attestation = result[0]
    if (
        attestation.get("source_role") != "supabase_read_only_user"
        or attestation.get("transaction_mode") != "on"
    ):
        raise ReaderUnavailable
    records = attestation.get("records")
    if records is None:
        return []
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise ReaderUnavailable
    return records


_COLUMN_QUERY = """
    SELECT a.attname AS name, pg_catalog.format_type(a.atttypid, a.atttypmod) AS kind,
           EXISTS (
               SELECT FROM pg_catalog.unnest(pk.indkey) WITH ORDINALITY AS keys(number, position)
               WHERE keys.number = a.attnum AND keys.position <= pk.indnkeyatts
           ) AS primary_key,
           (tn.nspname = 'pg_catalog' AND t.typname IN (
               'bool', 'bpchar', 'date', 'float4', 'float8', 'int2', 'int4', 'int8',
               'interval', 'name', 'numeric', 'oid', 'text', 'time', 'timestamp',
               'timestamptz', 'timetz', 'uuid', 'varchar'
           )) AS native_sort
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid
    JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
    JOIN pg_catalog.pg_namespace AS tn ON tn.oid = t.typnamespace
    LEFT JOIN pg_catalog.pg_index AS pk ON pk.indrelid = c.oid AND pk.indisprimary AND pk.indisvalid
    WHERE n.nspname = $1::text AND c.relname = $2::text AND c.relkind::text = $3::text
      AND a.attnum > 0 AND NOT a.attisdropped
    ORDER BY a.attnum
"""


def columns(project_key: str, relation_key: str) -> tuple[ReaderColumn, ...]:
    relation = _relation(project_key, relation_key)
    result = _query(
        project_key, _COLUMN_QUERY, [relation["schema"], relation["name"], relation["kind"]]
    )
    if not result or len(result) > 1600:
        raise ReaderUnavailable
    if any(
        set(item) != {"name", "kind", "primary_key", "native_sort"}
        or not isinstance(item.get("name"), str)
        or not 1 <= len(item["name"]) <= 63
        or "\x00" in item["name"]
        or not isinstance(item.get("kind"), str)
        or type(item.get("primary_key")) is not bool
        or type(item.get("native_sort")) is not bool
        for item in result
    ):
        raise ReaderUnavailable
    return tuple(ReaderColumn(**item) for item in result)


def _column_identifier(columns: tuple[ReaderColumn, ...], name: str):
    if not any(column.name == name for column in columns):
        raise ReaderUnavailable
    return sql.Identifier("source_row", name)


def _row_filter(columns: tuple[ReaderColumn, ...], query: str, column_filter: RowFilter | None):
    if len(query) > MAX_SEARCH_LENGTH or "\x00" in query:
        raise ReaderUnavailable
    predicates = [
        sql.SQL("""($1::text = '' OR pg_catalog.strpos(
            pg_catalog.lower(CAST(source_row AS text)), pg_catalog.lower($1::text)
        ) > 0)""")
    ]
    parameters = [query]
    if column_filter is not None:
        column = _column_identifier(columns, column_filter.column)
        if column_filter.operator == "exact":
            if len(column_filter.value) > MAX_FILTER_VALUE or "\x00" in column_filter.value:
                raise ReaderUnavailable
            predicates.append(sql.SQL("CAST({} AS text) = $2::text").format(column))
            parameters.append(column_filter.value)
        elif column_filter.operator == "null":
            predicates.append(sql.SQL("{} IS NULL").format(column))
        elif column_filter.operator == "not_null":
            predicates.append(sql.SQL("{} IS NOT NULL").format(column))
        else:
            raise ReaderUnavailable
    return sql.SQL(" AND ").join(predicates), parameters


def _row_statement(
    relation: dict,
    selected: tuple[ReaderColumn, ...],
    sort: str,
    descending: bool,
    condition,
    parameter_count: int,
):
    chosen = next((column for column in selected if column.name == sort), None)
    if sort and chosen is None:
        raise ReaderUnavailable
    order = []
    if chosen:
        column = sql.Identifier("source_row", chosen.name)
        key = (
            column if chosen.native_sort else sql.SQL('CAST({} AS text) COLLATE "C"').format(column)
        )
        direction = sql.SQL("DESC") if descending else sql.SQL("ASC")
        order.append(sql.SQL("{} {} NULLS LAST").format(key, direction))

    primary = [column for column in selected if column.primary_key]
    order.extend(
        sql.Identifier("source_row", column.name) for column in primary if column is not chosen
    )
    if not primary:
        order.append(sql.SQL('CAST(source_row AS text) COLLATE "C"'))

    return (
        sql.SQL(
            """
        SELECT {projection}
        FROM {relation} AS source_row
        WHERE {condition}
        ORDER BY {ordering}
        LIMIT {limit} OFFSET {offset}
        """
        )
        .format(
            projection=sql.SQL(", ").join(
                sql.SQL("CAST({} AS text) AS {}").format(
                    sql.Identifier("source_row", column.name), sql.Identifier(column.name)
                )
                for column in selected
            ),
            relation=sql.Identifier(relation["schema"], relation["name"]),
            condition=condition,
            ordering=sql.SQL(", ").join(order),
            limit=sql.SQL("$" + f"{parameter_count + 1}::int"),
            offset=sql.SQL("$" + f"{parameter_count + 2}::bigint"),
        )
        .as_string()
    )


def read_page(
    project_key: str,
    relation_key: str,
    selected: tuple[ReaderColumn, ...],
    *,
    query: str,
    sort: str,
    descending: bool,
    page: int,
    page_size: int,
    column_filter: RowFilter | None = None,
) -> ReaderPage:
    if (
        not selected
        or type(page) is not int
        or not 1 <= page <= MAX_PAGE
        or page_size not in PAGE_SIZES
    ):
        raise ReaderUnavailable
    relation = _relation(project_key, relation_key)
    condition, parameters = _row_filter(selected, query, column_filter)
    statement = _row_statement(relation, selected, sort, descending, condition, len(parameters))
    result = _query(project_key, statement, [*parameters, page_size + 1, (page - 1) * page_size])
    expected = {column.name for column in selected}
    if len(result) > page_size + 1 or any(
        row.keys() != expected
        or any(value is not None and not isinstance(value, str) for value in row.values())
        for row in result
    ):
        raise ReaderUnavailable
    return ReaderPage(
        rows=tuple(tuple(row[column.name] for column in selected) for row in result[:page_size]),
        has_next=page < MAX_PAGE and len(result) > page_size,
    )


def distinct_values(project_key, relation_key, columns, column_name):
    relation = _relation(project_key, relation_key)
    column = _column_identifier(columns, column_name)
    statement = sql.SQL("""
        SELECT DISTINCT CAST({column} AS text) COLLATE "C" AS value
        FROM {relation} AS source_row
        WHERE {column} IS NOT NULL AND pg_catalog.length(CAST({column} AS text)) <= $1::int
        ORDER BY value LIMIT $2::int
    """).format(
        column=column,
        relation=sql.Identifier(relation["schema"], relation["name"]),
    )
    rows = _query(
        project_key,
        statement.as_string(),
        [MAX_FILTER_VALUE, DISTINCT_LIMIT + 1],
        timeout=5,
    )
    values = [row.get("value") for row in rows]
    if len(values) > DISTINCT_LIMIT + 1 or any(
        not isinstance(value, str) or len(value) > MAX_FILTER_VALUE for value in values
    ):
        raise ReaderUnavailable
    return {"values": values[:DISTINCT_LIMIT], "more": len(values) > DISTINCT_LIMIT}


_ESTIMATE_QUERY = """
    SELECT CASE WHEN c.reltuples >= 0 THEN c.reltuples::bigint END AS estimate
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = $1::text AND c.relname = $2::text AND c.relkind::text = $3::text
"""


def _count_value(value, estimate=None):
    if type(value) is int and 0 <= value <= COUNT_LIMIT:
        return {"value": value, "kind": "exact"}
    if type(estimate) is int and estimate >= 0 and (value is None or estimate >= value):
        return {"value": estimate, "kind": "estimate"}
    if type(value) is int and value == COUNT_LIMIT + 1:
        return {"value": value, "kind": "at_least"}
    return None


def row_counts(project_key, relation_key, columns, *, query, column_filter):
    relation = _relation(project_key, relation_key)
    source = sql.Identifier(relation["schema"], relation["name"])
    total = sql.SQL(
        "(SELECT pg_catalog.count(*) FROM (SELECT 1 FROM {} LIMIT {}) AS bounded_total)"
    ).format(source, sql.Literal(COUNT_LIMIT + 1))
    # Report a lower bound beyond the scan budget rather than presenting it as exact.
    parameters = []
    matches = sql.SQL("NULL::bigint")
    if query or column_filter is not None:
        condition, parameters = _row_filter(columns, query, column_filter)
        matches = sql.SQL(
            "(SELECT pg_catalog.count(*) FROM "
            "(SELECT 1 FROM {} AS source_row WHERE {} LIMIT {}) AS bounded_matches)"
        ).format(source, condition, sql.Literal(COUNT_LIMIT + 1))
    statement = sql.SQL("SELECT {} AS total, {} AS matches").format(total, matches)
    try:
        rows = _query(project_key, statement.as_string(), parameters, timeout=5)
    except ReaderUnavailable:
        rows = []
    result = rows[0] if len(rows) == 1 else {}
    raw_total = result.get("total")
    estimate = None
    if raw_total is None or raw_total == COUNT_LIMIT + 1:
        try:
            estimates = _query(
                project_key,
                _ESTIMATE_QUERY,
                [relation["schema"], relation["name"], relation["kind"]],
                timeout=3,
            )
        except ReaderUnavailable:
            estimates = []
        if len(estimates) == 1:
            estimate = estimates[0].get("estimate")
    return {
        "total": _count_value(raw_total, estimate),
        "matches": _count_value(result.get("matches")),
    }
