"""Core engine for sql-csv-cli.

The module is intentionally dependency free: it uses only the Python standard
library.  CSV/TSV files are parsed with :mod:`csv`, loaded into an in-memory
:mod:`sqlite3` database, queried with plain SQL, and rendered in a handful of
text formats.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

__all__ = [
    "CSV_DELIMITERS",
    "OUTPUT_FORMATS",
    "ColumnInfo",
    "SchemaInfo",
    "TableInfo",
    "QueryResult",
    "SqlCsvError",
    "LoadError",
    "QueryError",
    "derive_table_name",
    "sanitize_table_name",
    "normalize_delimiter",
    "detect_delimiter",
    "infer_column_type",
    "connect",
    "load_csv",
    "execute_query",
    "get_schema",
    "format_schema",
    "format_table",
    "format_csv",
    "format_json",
    "format_jsonl",
    "format_markdown",
    "format_output",
]

#: Delimiters considered during automatic detection.
CSV_DELIMITERS = (",", "\t", ";")

#: Supported output formats.
OUTPUT_FORMATS = ("table", "csv", "json", "jsonl", "markdown")

_INTEGER_RE = re.compile(r"^[+-]?\d+$")
_REAL_RE = re.compile(
    r"^[+-]?(?:(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+|\d+)$"
)

_SQLITE_INT_MIN = -(2 ** 63)
_SQLITE_INT_MAX = 2 ** 63 - 1


class SqlCsvError(Exception):
    """Base class for all expected sql-csv-cli failures."""


class LoadError(SqlCsvError):
    """Raised when a CSV/TSV file cannot be read or loaded."""


class QueryError(SqlCsvError):
    """Raised when a SQL query cannot be executed."""


# ---------------------------------------------------------------------------
# Data containers
# ---------------------------------------------------------------------------


@dataclass
class ColumnInfo:
    """A single table column."""

    name: str
    type: str


@dataclass
class TableInfo:
    """Information about a table that was just loaded."""

    name: str
    columns: List[ColumnInfo]
    row_count: int
    delimiter: str


@dataclass
class SchemaInfo:
    """Information about a table currently present in the database."""

    name: str
    columns: List[ColumnInfo]
    row_count: int


@dataclass
class QueryResult:
    """The result of executing a SQL statement."""

    columns: List[str]
    rows: List[Tuple[Any, ...]]


# ---------------------------------------------------------------------------
# Names and delimiters
# ---------------------------------------------------------------------------


def sanitize_table_name(name: str) -> str:
    """Turn *name* into a safe, SQL-friendly table identifier.

    Invalid characters are replaced with underscores, repeated underscores are
    collapsed, and a leading digit is prefixed with an underscore.  The result
    is always non-empty.
    """

    cleaned = re.sub(r"[^0-9A-Za-z_]+", "_", str(name))
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        return "table"
    if cleaned[0].isdigit():
        cleaned = "_" + cleaned
    return cleaned


def derive_table_name(path: str) -> str:
    """Derive a sanitized table name from a file path (e.g. ``users.csv``)."""

    stem = os.path.splitext(os.path.basename(path))[0]
    return sanitize_table_name(stem)


def normalize_delimiter(value: Optional[str]) -> Optional[str]:
    """Validate/normalize a user supplied delimiter.

    ``None`` means auto-detect.  Common aliases such as ``tab`` and ``\\t`` are
    accepted.  Raises :class:`ValueError` for anything that is not exactly one
    character long.
    """

    if value is None:
        return None
    text = str(value)
    aliases = {
        "tab": "\t",
        "\\t": "\t",
        "comma": ",",
        "semicolon": ";",
        "pipe": "|",
        "space": " ",
    }
    lowered = text.lower()
    if lowered in aliases:
        text = aliases[lowered]
    if len(text) != 1:
        raise ValueError(
            "delimiter must be a single character "
            "(use 'tab' or '\\t' for a tab character)"
        )
    if text in ("\r", "\n"):
        raise ValueError("delimiter cannot be a newline character")
    return text


def _extension_default(filename: str) -> str:
    extension = os.path.splitext(filename)[1].lower()
    if extension in (".tsv", ".tab"):
        return "\t"
    return ","


def _consistent_delimiter(sample: str, delimiter: str) -> Optional[int]:
    """Return the field count if *delimiter* parses consistently, else None."""

    try:
        field_counts: List[int] = []
        for row in csv.reader(io.StringIO(sample), delimiter=delimiter):
            if len(field_counts) >= 25:
                break
            if not row or all(cell == "" for cell in row):
                continue
            field_counts.append(len(row))
    except csv.Error:
        return None
    if not field_counts:
        return None
    if field_counts[0] <= 1:
        return None
    if len(set(field_counts)) != 1:
        return None
    return field_counts[0]


def detect_delimiter(text: str, filename: str = "") -> str:
    """Detect the delimiter used by CSV *text*.

    Candidates are comma, tab and semicolon.  A delimiter is considered a good
    match when the first several records all contain the same number (> 1) of
    fields.  The file extension is used as a tie breaker, then
    :class:`csv.Sniffer`, and finally a sensible default.
    """

    preferred = _extension_default(filename)
    sample = text[:131072]
    if len(text) > len(sample) and "\n" in sample:
        # The sample may end in the middle of a record; drop that partial line.
        sample = sample.rsplit("\n", 1)[0]
    if not sample.strip():
        return preferred

    matches = [
        delimiter
        for delimiter in CSV_DELIMITERS
        if _consistent_delimiter(sample, delimiter) is not None
    ]
    if preferred in matches:
        return preferred
    if matches:
        return matches[0]

    try:
        sniffed = csv.Sniffer().sniff(sample, delimiters=",\t;")
        if sniffed.delimiter in CSV_DELIMITERS:
            return sniffed.delimiter
    except csv.Error:
        pass
    return preferred


# ---------------------------------------------------------------------------
# Type inference
# ---------------------------------------------------------------------------


def infer_column_type(values: Sequence[Optional[str]]) -> str:
    """Infer ``INTEGER``, ``REAL`` or ``TEXT`` from raw CSV values.

    Empty/whitespace-only values are treated as NULL and do not influence the
    inference.  A column with no values at all is typed ``TEXT``.
    """

    saw_value = False
    all_integer = True
    integers_fit_sqlite = True
    all_real = True

    for raw in values:
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        saw_value = True

        if all_integer:
            if not _INTEGER_RE.match(text):
                all_integer = False
            else:
                try:
                    integer_value = int(text)
                except (ValueError, OverflowError):
                    # Absurdly long integers can hit Python's digit limit.
                    all_integer = False
                else:
                    if not (_SQLITE_INT_MIN <= integer_value <= _SQLITE_INT_MAX):
                        integers_fit_sqlite = False

        if all_real:
            if not _REAL_RE.match(text):
                all_real = False
            else:
                try:
                    number = float(text)
                except (ValueError, OverflowError):
                    all_real = False
                else:
                    if not math.isfinite(number):
                        all_real = False

        if not all_integer and not all_real:
            return "TEXT"

    if not saw_value:
        return "TEXT"
    if all_integer:
        # SQLite binds signed 64-bit integers; keep larger values as exact text.
        return "INTEGER" if integers_fit_sqlite else "TEXT"
    if all_real:
        return "REAL"
    return "TEXT"


def _convert_value(raw: Optional[str], sql_type: str) -> Any:
    """Convert a raw CSV string to a Python value for SQLite."""

    if raw is None:
        return None
    text = raw.strip()
    if text == "":
        return None
    if sql_type == "INTEGER":
        try:
            number = int(text)
        except (ValueError, OverflowError):  # pragma: no cover - inference guards this
            return raw
        if _SQLITE_INT_MIN <= number <= _SQLITE_INT_MAX:
            return number
        return raw
    if sql_type == "REAL":
        try:
            number = float(text)
        except (ValueError, OverflowError):  # pragma: no cover - inference guards this
            return raw
        if math.isfinite(number):
            return number
        return raw
    return raw


# ---------------------------------------------------------------------------
# Loading CSV files
# ---------------------------------------------------------------------------


def quote_identifier(name: str) -> str:
    """Quote a SQLite identifier, escaping embedded double quotes."""

    return '"' + str(name).replace('"', '""') + '"'


def _make_column_names(header: Sequence[str]) -> List[str]:
    """Create unique column names from a raw CSV header row."""

    names: List[str] = []
    used = set()
    for index, cell in enumerate(header, start=1):
        base = str(cell).strip() or "column_%d" % index
        candidate = base
        suffix = 2
        while candidate.casefold() in used:
            candidate = "%s_%d" % (base, suffix)
            suffix += 1
        used.add(candidate.casefold())
        names.append(candidate)
    return names


def _read_csv_rows(
    path: str, delimiter: Optional[str], encoding: str
) -> Tuple[str, List[str], List[List[str]]]:
    try:
        with open(path, "r", encoding=encoding, newline="") as handle:
            content = handle.read()
    except FileNotFoundError:
        raise LoadError("file not found: %s" % path) from None
    except IsADirectoryError:
        raise LoadError("expected a file but got a directory: %s" % path) from None
    except UnicodeDecodeError as exc:
        raise LoadError(
            "cannot decode %s using encoding %s: %s" % (path, encoding, exc)
        ) from None
    except OSError as exc:
        raise LoadError("cannot read %s: %s" % (path, exc)) from None

    if not content.strip():
        raise LoadError("CSV file is empty: %s" % path)

    resolved_delimiter = delimiter or detect_delimiter(content, filename=path)

    try:
        parsed = list(csv.reader(io.StringIO(content), delimiter=resolved_delimiter))
    except csv.Error as exc:
        raise LoadError("cannot parse %s as CSV: %s" % (path, exc)) from None

    # Ignore blank lines (a line of delimiters with no content is kept).
    rows = [row for row in parsed if row and any(cell.strip() for cell in row)]
    if not rows:
        raise LoadError("CSV file has no header row: %s" % path)

    header, data_rows = rows[0], rows[1:]
    expected = len(header)
    for line_number, row in enumerate(data_rows, start=2):
        if len(row) != expected:
            raise LoadError(
                "%s: row %d has %d field(s), expected %d"
                % (path, line_number, len(row), expected)
            )
    return resolved_delimiter, header, data_rows


def connect() -> sqlite3.Connection:
    """Create a new in-memory SQLite connection."""

    return sqlite3.connect(":memory:")


def load_csv(
    conn: sqlite3.Connection,
    table: str,
    path: str,
    delimiter: Optional[str] = None,
    infer_types: bool = True,
    encoding: str = "utf-8-sig",
) -> TableInfo:
    """Load a CSV/TSV file into *table* inside *conn*.

    The delimiter is auto-detected when *delimiter* is ``None``.  Column types
    are inferred from the data unless *infer_types* is false, in which case all
    columns are ``TEXT``.  Empty cells become SQL ``NULL`` values.
    """

    table = str(table)
    if not table.strip():
        raise LoadError("table name cannot be empty")

    existing = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
        (table,),
    ).fetchone()
    if existing:
        raise LoadError("table already exists: %s" % table)

    resolved_delimiter, header, data_rows = _read_csv_rows(path, delimiter, encoding)
    column_names = _make_column_names(header)

    if infer_types:
        column_types = [
            infer_column_type([row[index] for row in data_rows])
            for index in range(len(column_names))
        ]
    else:
        column_types = ["TEXT"] * len(column_names)

    columns = [
        ColumnInfo(name=name, type=sql_type)
        for name, sql_type in zip(column_names, column_types)
    ]

    create_sql = "CREATE TABLE %s (%s)" % (
        quote_identifier(table),
        ", ".join(
            "%s %s" % (quote_identifier(column.name), column.type)
            for column in columns
        ),
    )

    try:
        conn.execute(create_sql)
        if data_rows:
            converted = [
                tuple(
                    _convert_value(row[index], column_types[index])
                    for index in range(len(column_names))
                )
                for row in data_rows
            ]
            placeholders = ", ".join("?" for _ in column_names)
            conn.executemany(
                "INSERT INTO %s VALUES (%s)"
                % (quote_identifier(table), placeholders),
                converted,
            )
        conn.commit()
    except sqlite3.Error as exc:
        try:
            conn.execute("DROP TABLE IF EXISTS %s" % quote_identifier(table))
        except sqlite3.Error:  # pragma: no cover - best-effort cleanup
            pass
        raise LoadError("cannot load %s into table %s: %s" % (path, table, exc)) from None

    return TableInfo(
        name=table,
        columns=columns,
        row_count=len(data_rows),
        delimiter=resolved_delimiter,
    )


# ---------------------------------------------------------------------------
# Querying and schema introspection
# ---------------------------------------------------------------------------


def execute_query(conn: sqlite3.Connection, sql: str) -> QueryResult:
    """Execute *sql* and return the column names and rows."""

    if sql is None or not sql.strip():
        raise QueryError("query is empty")

    cursor = conn.cursor()
    try:
        cursor.execute(sql)
        if cursor.description is None:
            return QueryResult(columns=[], rows=[])
        columns = [str(item[0]) for item in cursor.description]
        rows = [tuple(row) for row in cursor.fetchall()]
    except sqlite3.Error as exc:
        raise QueryError(str(exc)) from None
    finally:
        cursor.close()
    return QueryResult(columns=columns, rows=rows)


def get_schema(conn: sqlite3.Connection) -> List[SchemaInfo]:
    """Return schema information for every user table in *conn*."""

    table_names = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]

    schemas: List[SchemaInfo] = []
    for table_name in table_names:
        columns = [
            ColumnInfo(name=row[1], type=row[2] or "TEXT")
            for row in conn.execute(
                "PRAGMA table_info(%s)" % quote_identifier(table_name)
            ).fetchall()
        ]
        row_count = conn.execute(
            "SELECT COUNT(*) FROM %s" % quote_identifier(table_name)
        ).fetchone()[0]
        schemas.append(
            SchemaInfo(name=table_name, columns=columns, row_count=row_count)
        )
    return schemas


def _plural_rows(count: int) -> str:
    return "%d row%s" % (count, "" if count == 1 else "s")


def format_schema(schemas: Sequence[SchemaInfo]) -> str:
    """Render schema information as readable plain text."""

    if not schemas:
        return "No tables loaded."

    blocks: List[str] = []
    for schema in schemas:
        lines = ["Table: %s (%s)" % (schema.name, _plural_rows(schema.row_count))]
        if schema.columns:
            width = max(len(column.name) for column in schema.columns)
            for column in schema.columns:
                lines.append("  %s  %s" % (column.name.ljust(width), column.type))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _one_line(value: Any) -> str:
    """Render a value safe for a single-line table cell."""

    return (
        _text(value)
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def _numeric_column(rows: Sequence[Sequence[Any]], index: int) -> bool:
    seen = False
    for row in rows:
        if index >= len(row):
            continue
        value = row[index]
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        seen = True
    return seen


def format_table(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Render rows as a clean, aligned ASCII table."""

    if not columns:
        return ""

    headers = [_one_line(column) for column in columns]
    width_count = len(headers)
    cells: List[List[str]] = []
    for row in rows:
        padded = list(row) + [None] * max(0, width_count - len(row))
        cells.append([_one_line(value) for value in padded[:width_count]])

    right_aligned = [_numeric_column(rows, index) for index in range(width_count)]
    widths = []
    for index in range(width_count):
        width = len(headers[index])
        for cell in cells:
            width = max(width, len(cell[index]))
        widths.append(width)

    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"

    def render(values: Sequence[str], align_headers: bool = False) -> str:
        parts = []
        for index, value in enumerate(values):
            if right_aligned[index] and not align_headers:
                text = value.rjust(widths[index])
            else:
                text = value.ljust(widths[index])
            parts.append(" " + text + " ")
        return "|" + "|".join(parts) + "|"

    lines = [border, render(headers, align_headers=True), border]
    lines.extend(render(cell) for cell in cells)
    if cells:
        lines.append(border)
    return "\n".join(lines)


def format_csv(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Render rows as CSV (with a header row)."""

    if not columns:
        return ""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(list(columns))
    for row in rows:
        writer.writerow(["" if value is None else value for value in row])
    return buffer.getvalue().rstrip("\n")


def _json_keys(columns: Sequence[str]) -> List[str]:
    keys: List[str] = []
    used = set()
    for index, column in enumerate(columns, start=1):
        base = str(column) if column is not None and str(column) else "column_%d" % index
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = "%s_%d" % (base, suffix)
            suffix += 1
        used.add(candidate)
        keys.append(candidate)
    return keys


def _json_default(value: Any) -> Any:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def format_json(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Render rows as a JSON array of objects."""

    keys = _json_keys(columns)
    records = [dict(zip(keys, row)) for row in rows]
    return json.dumps(
        records, indent=2, ensure_ascii=False, default=_json_default
    )


def format_jsonl(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Render one JSON object per line (JSON Lines)."""

    keys = _json_keys(columns)
    return "\n".join(
        json.dumps(dict(zip(keys, row)), ensure_ascii=False, default=_json_default)
        for row in rows
    )


def _markdown_cell(value: Any) -> str:
    return (
        _text(value)
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r\n", "<br>")
        .replace("\n", "<br>")
        .replace("\r", "<br>")
        .replace("\t", " ")
    )


def format_markdown(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Render rows as a GitHub-flavoured Markdown table."""

    if not columns:
        return ""
    lines = [
        "| " + " | ".join(_markdown_cell(column) for column in columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    for row in rows:
        padded = list(row) + [None] * max(0, len(columns) - len(row))
        lines.append(
            "| "
            + " | ".join(_markdown_cell(value) for value in padded[: len(columns)])
            + " |"
        )
    return "\n".join(lines)


def format_output(
    fmt: str, columns: Sequence[str], rows: Sequence[Sequence[Any]]
) -> str:
    """Dispatch to the formatter named by *fmt*."""

    formatters = {
        "table": format_table,
        "csv": format_csv,
        "json": format_json,
        "jsonl": format_jsonl,
        "markdown": format_markdown,
    }
    try:
        formatter = formatters[fmt]
    except KeyError:
        raise ValueError("unsupported output format: %s" % fmt) from None
    return formatter(columns, rows)
