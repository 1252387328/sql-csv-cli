"""Command-line interface for sql-csv-cli."""

from __future__ import annotations

import argparse
import codecs
import sys
from typing import List, Optional, Sequence, Tuple

from . import __version__
from .core import (
    OUTPUT_FORMATS,
    SqlCsvError,
    connect,
    derive_table_name,
    execute_query,
    format_output,
    format_schema,
    get_schema,
    load_csv,
    normalize_delimiter,
)

_EPILOG = """\
examples:
  # Table name is derived from the filename: users.csv -> table "users"
  sql-csv-cli users.csv -q "SELECT * FROM users WHERE age > 30"

  # Join two files and aggregate
  sql-csv-cli users.csv orders.csv \\
      -q "SELECT u.name, SUM(o.amount) AS total
          FROM users u JOIN orders o ON o.user_id = u.id
          GROUP BY u.name ORDER BY total DESC"

  # Explicit table names
  sql-csv-cli -t people=data/people.csv -t jobs=data/jobs.csv \\
      -q "SELECT * FROM people JOIN jobs USING (person_id)"

  # Inspect the detected schema without running a query
  sql-csv-cli users.csv --schema

  # Read the query from a file and write JSON output to a file
  sql-csv-cli users.csv --query-file report.sql --format json -o out.json

  # A tab-separated file is detected automatically; --delimiter can force it
  sql-csv-cli data.tsv -q "SELECT COUNT(*) AS n FROM data"
  sql-csv-cli data.txt --delimiter ';' -q "SELECT * FROM data"
"""


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the command-line interface."""

    parser = argparse.ArgumentParser(
        prog="sql-csv-cli",
        description=(
            "Query one or more local CSV/TSV files with SQL. Files are loaded "
            "into an in-memory SQLite database, so no external database or "
            "third-party package is required."
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "files",
        nargs="*",
        metavar="FILE",
        help="CSV/TSV file to load; the table name is derived from the filename",
    )
    parser.add_argument(
        "-t",
        "--table",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help=(
            "load PATH as table NAME (repeatable); when NAME= is omitted the "
            "table name is derived from PATH"
        ),
    )
    parser.add_argument(
        "-q",
        "--query",
        metavar="SQL",
        help="SQL query to execute",
    )
    parser.add_argument(
        "--query-file",
        metavar="PATH",
        help="read the SQL query from PATH instead of --query",
    )
    parser.add_argument(
        "--schema",
        action="store_true",
        help="print the schemas of the loaded tables and exit (no query runs)",
    )
    parser.add_argument(
        "--delimiter",
        metavar="CHAR",
        help=(
            "field delimiter for all input files; auto-detected by default. "
            "Use 'tab' or '\\t' for a tab character"
        ),
    )
    parser.add_argument(
        "--no-infer-types",
        action="store_true",
        help="keep every column as TEXT instead of inferring INTEGER/REAL/TEXT",
    )
    parser.add_argument(
        "--encoding",
        default="utf-8-sig",
        metavar="ENCODING",
        help="text encoding used to read CSV/TSV and query files (default: utf-8-sig)",
    )
    parser.add_argument(
        "--format",
        choices=OUTPUT_FORMATS,
        default="table",
        help="output format (default: table)",
    )
    parser.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="write output to PATH instead of standard output",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="%(prog)s " + __version__,
    )
    return parser


def _collect_inputs(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> List[Tuple[str, str]]:
    """Combine positional files and -t/--table entries into (table, path)."""

    specs: List[Tuple[str, str]] = []

    for path in args.files:
        specs.append((derive_table_name(path), path))

    for raw in args.table:
        if "=" in raw:
            name, path = raw.split("=", 1)
            name = name.strip()
            path = path.strip()
            if not name:
                parser.error("table name cannot be empty in: %s" % raw)
            if not path:
                parser.error("file path cannot be empty in: %s" % raw)
        else:
            path = raw.strip()
            if not path:
                parser.error("file path cannot be empty in: %s" % raw)
            name = derive_table_name(path)
        specs.append((name, path))

    if not specs:
        parser.error(
            "at least one CSV/TSV file is required "
            "(pass a FILE or use -t NAME=PATH)"
        )

    seen = {}
    for name, _path in specs:
        key = name.casefold()
        if key in seen:
            parser.error("duplicate table name: %s" % name)
        seen[key] = name

    return specs


def _read_query_file(path: str, encoding: str = "utf-8-sig") -> str:
    try:
        with open(path, "r", encoding=encoding, newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        raise SqlCsvError("query file not found: %s" % path) from None
    except IsADirectoryError:
        raise SqlCsvError("expected a query file but got a directory: %s" % path) from None
    except UnicodeDecodeError as exc:
        raise SqlCsvError("cannot decode query file %s: %s" % (path, exc)) from None
    except OSError as exc:
        raise SqlCsvError("cannot read query file %s: %s" % (path, exc)) from None


def _emit(text: str, output: Optional[str]) -> None:
    if text and not text.endswith("\n"):
        text += "\n"
    if output:
        try:
            with open(output, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
        except OSError as exc:
            raise SqlCsvError("cannot write output file %s: %s" % (output, exc)) from None
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def _run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.query is not None and args.query_file is not None:
        parser.error("use either --query or --query-file, not both")
    if args.schema and (args.query is not None or args.query_file is not None):
        parser.error("--schema cannot be combined with --query or --query-file")
    if not args.schema and args.query is None and args.query_file is None:
        parser.error("one of --query/-q, --query-file, or --schema is required")

    try:
        delimiter = normalize_delimiter(args.delimiter)
    except ValueError as exc:
        parser.error(str(exc))

    try:
        codecs.lookup(args.encoding)
    except LookupError:
        parser.error("unknown encoding: %s" % args.encoding)

    inputs = _collect_inputs(args, parser)

    connection = connect()
    try:
        for table, path in inputs:
            load_csv(
                connection,
                table,
                path,
                delimiter=delimiter,
                infer_types=not args.no_infer_types,
                encoding=args.encoding,
            )

        if args.schema:
            text = format_schema(get_schema(connection))
        else:
            sql = (
                args.query
                if args.query is not None
                else _read_query_file(args.query_file, args.encoding)
            )
            result = execute_query(connection, sql)
            text = format_output(args.format, result.columns, result.rows)
    finally:
        connection.close()

    _emit(text, args.output)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point.  Returns a process exit code."""

    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        return _run(args, parser)
    except SqlCsvError as exc:
        print("%s: error: %s" % (parser.prog, exc), file=sys.stderr)
        return 1
    except (OSError, UnicodeError, LookupError) as exc:
        print("%s: error: %s" % (parser.prog, exc), file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
