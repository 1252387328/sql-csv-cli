"""Comprehensive unittest suite for sql-csv-cli."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sql_csv_cli import __version__
from sql_csv_cli.cli import main
from sql_csv_cli.core import (
    LoadError,
    QueryError,
    connect,
    derive_table_name,
    detect_delimiter,
    execute_query,
    format_csv,
    format_json,
    format_jsonl,
    format_markdown,
    format_output,
    format_schema,
    format_table,
    get_schema,
    infer_column_type,
    load_csv,
    normalize_delimiter,
    sanitize_table_name,
)


def run_cli(*args):
    """Run the CLI in a subprocess and return the CompletedProcess."""

    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(PROJECT_ROOT) + (
        os.pathsep + existing if existing else ""
    )
    return subprocess.run(
        [sys.executable, "-m", "sql_csv_cli.cli", *[str(arg) for arg in args]],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


class TempDirTestCase(unittest.TestCase):
    """Base class providing a temporary directory and file helpers."""

    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp_dir.cleanup)
        self.tmp = Path(self._temp_dir.name)

    def write(self, name, content, encoding="utf-8"):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding=encoding)
        return path

    def load(self, name, content, table=None, **kwargs):
        path = self.write(name, content)
        conn = connect()
        self.addCleanup(conn.close)
        info = load_csv(
            conn,
            table or derive_table_name(str(path)),
            str(path),
            **kwargs,
        )
        return conn, info


# ---------------------------------------------------------------------------
# Type inference
# ---------------------------------------------------------------------------


class TypeInferenceTests(TempDirTestCase):
    def test_detects_integer_real_and_text(self):
        self.assertEqual(infer_column_type(["1", "2", "-3", "+4"]), "INTEGER")
        self.assertEqual(infer_column_type(["1", "2.5", "-0.25"]), "REAL")
        self.assertEqual(infer_column_type(["1", "2", "abc"]), "TEXT")

    def test_empty_values_do_not_affect_inference(self):
        self.assertEqual(infer_column_type(["", "1", "  ", "2"]), "INTEGER")
        self.assertEqual(infer_column_type(["", "  "]), "TEXT")

    def test_scientific_notation_is_real(self):
        self.assertEqual(infer_column_type(["1e3", "2.5E-2", ".5"]), "REAL")

    def test_special_float_words_are_text(self):
        self.assertEqual(infer_column_type(["nan", "inf", "1.0"]), "TEXT")

    def test_loading_applies_inferred_types(self):
        conn, info = self.load(
            "scores.csv",
            "id,name,score\n1,Alice,10\n2,Bob,20.5\n3,Carol,\n",
        )
        types = {column.name: column.type for column in info.columns}
        self.assertEqual(types, {"id": "INTEGER", "name": "TEXT", "score": "REAL"})
        self.assertEqual(info.row_count, 3)

        total, count = conn.execute(
            "SELECT SUM(score), COUNT(score) FROM scores"
        ).fetchone()
        self.assertAlmostEqual(total, 30.5)
        self.assertEqual(count, 2)

        value_type = conn.execute(
            "SELECT typeof(score) FROM scores WHERE id = 1"
        ).fetchone()[0]
        self.assertEqual(value_type, "real")

    def test_empty_cells_become_null(self):
        conn, _info = self.load(
            "scores.csv",
            "id,score\n1,10\n2,\n3,30\n",
        )
        null_count = conn.execute(
            "SELECT COUNT(*) FROM scores WHERE score IS NULL"
        ).fetchone()[0]
        self.assertEqual(null_count, 1)
        self.assertEqual(
            conn.execute("SELECT SUM(score) FROM scores").fetchone()[0], 40
        )

    def test_integers_outside_sqlite_range_become_text(self):
        self.assertEqual(infer_column_type(["9223372036854775807"]), "INTEGER")
        self.assertEqual(infer_column_type(["-9223372036854775808"]), "INTEGER")
        self.assertEqual(infer_column_type(["9223372036854775808"]), "TEXT")
        self.assertEqual(
            infer_column_type(["123456789012345678901234567890"]), "TEXT"
        )

        conn, info = self.load(
            "big.csv", "id\n9223372036854775808\n"
        )
        self.assertEqual(info.columns[0].type, "TEXT")
        self.assertEqual(
            conn.execute("SELECT id FROM big").fetchone()[0],
            "9223372036854775808",
        )

    def test_no_infer_types_keeps_text(self):
        conn, info = self.load(
            "scores.csv",
            "id,score\n1,10\n2,20.5\n",
            infer_types=False,
        )
        self.assertEqual([column.type for column in info.columns], ["TEXT", "TEXT"])
        self.assertEqual(
            conn.execute("SELECT typeof(score) FROM scores WHERE id = 1").fetchone()[0],
            "text",
        )
        # Numeric SQL operators still work through SQLite's affinity rules.
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM scores WHERE score > 15"
            ).fetchone()[0],
            1,
        )


# ---------------------------------------------------------------------------
# Delimiter detection
# ---------------------------------------------------------------------------


class DelimiterTests(TempDirTestCase):
    def test_detects_comma(self):
        self.assertEqual(detect_delimiter("a,b\n1,2\n3,4\n"), ",")

    def test_detects_tab(self):
        self.assertEqual(detect_delimiter("a\tb\n1\t2\n3\t4\n"), "\t")

    def test_detects_semicolon(self):
        self.assertEqual(detect_delimiter("a;b\n1;2\n3;4\n"), ";")

    def test_extension_breaks_ties(self):
        text = "a,b\tc\n1,2\t3\n"
        self.assertEqual(detect_delimiter(text, "data.tsv"), "\t")
        self.assertEqual(detect_delimiter(text, "data.csv"), ",")

    def test_quoted_commas_do_not_confuse_detection(self):
        text = '"Smith, John",25\n"Doe, Jane",30\n'
        self.assertEqual(detect_delimiter(text), ",")

    def test_semicolon_file_with_commas_in_values(self):
        text = 'name;city\nAlice;"Paris, FR"\nBob;"London, UK"\n'
        self.assertEqual(detect_delimiter(text), ";")

    def test_header_only_file(self):
        self.assertEqual(detect_delimiter("a;b;c\n"), ";")

    def test_single_column_defaults(self):
        self.assertEqual(detect_delimiter("name\nAlice\nBob\n", "data.csv"), ",")
        self.assertEqual(detect_delimiter("name\nAlice\nBob\n", "data.tsv"), "\t")

    def test_normalize_delimiter(self):
        self.assertEqual(normalize_delimiter(None), None)
        self.assertEqual(normalize_delimiter("\t"), "\t")
        self.assertEqual(normalize_delimiter("tab"), "\t")
        self.assertEqual(normalize_delimiter("\\t"), "\t")
        self.assertEqual(normalize_delimiter("semicolon"), ";")
        self.assertEqual(normalize_delimiter("|"), "|")
        with self.assertRaises(ValueError):
            normalize_delimiter(";;")
        with self.assertRaises(ValueError):
            normalize_delimiter("")

    def test_load_semicolon_file_automatically(self):
        conn, info = self.load("data.csv", "name;score\nAlice;10\nBob;20\n")
        self.assertEqual(info.delimiter, ";")
        self.assertEqual([column.name for column in info.columns], ["name", "score"])
        self.assertEqual(
            conn.execute("SELECT SUM(score) FROM data").fetchone()[0], 30
        )

    def test_explicit_delimiter_overrides_detection(self):
        conn, info = self.load(
            "data.txt",
            "name|score\nAlice|10\nBob|20\n",
            delimiter="|",
        )
        self.assertEqual(info.delimiter, "|")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM data").fetchone()[0], 2
        )

    def test_tsv_file_is_detected_without_extension(self):
        conn, info = self.load("data.txt", "name\tscore\nAlice\t10\nBob\t20\n")
        self.assertEqual(info.delimiter, "\t")
        self.assertEqual(
            conn.execute("SELECT SUM(score) FROM data").fetchone()[0], 30
        )


# ---------------------------------------------------------------------------
# Loading and schema introspection
# ---------------------------------------------------------------------------


class LoadingTests(TempDirTestCase):
    def test_table_name_derivation_and_sanitizing(self):
        self.assertEqual(derive_table_name("data/users.csv"), "users")
        self.assertEqual(derive_table_name("My Reports 2024.csv"), "My_Reports_2024")
        self.assertEqual(derive_table_name("orders.v2.csv"), "orders_v2")
        self.assertEqual(derive_table_name("2024.csv"), "_2024")
        self.assertEqual(sanitize_table_name("!!!"), "table")
        self.assertEqual(sanitize_table_name("a  b"), "a_b")

    def test_duplicate_and_empty_headers_are_made_unique(self):
        conn, info = self.load(
            "weird.csv",
            "id,name,name,\n1,Alice,Al,extra\n",
        )
        self.assertEqual(
            [column.name for column in info.columns],
            ["id", "name", "name_2", "column_4"],
        )
        row = conn.execute('SELECT "id", "name", "name_2", "column_4" FROM weird').fetchone()
        self.assertEqual(row, (1, "Alice", "Al", "extra"))

    def test_quoted_values_with_commas_and_newlines(self):
        conn, _info = self.load(
            "notes.csv",
            'id,note\n1,"hello, world"\n2,"line one\nline two"\n',
        )
        self.assertEqual(
            conn.execute("SELECT note FROM notes WHERE id = 1").fetchone()[0],
            "hello, world",
        )
        self.assertEqual(
            conn.execute("SELECT note FROM notes WHERE id = 2").fetchone()[0],
            "line one\nline two",
        )

    def test_crlf_line_endings_and_bom(self):
        path = self.tmp / "crlf.csv"
        path.write_bytes(
            b"\xef\xbb\xbfname,note\r\nAlice,hello\r\nBob,world\r\n"
        )
        conn = connect()
        self.addCleanup(conn.close)
        info = load_csv(conn, "crlf", str(path))
        self.assertEqual([column.name for column in info.columns], ["name", "note"])
        self.assertEqual(info.row_count, 2)
        self.assertEqual(
            conn.execute("SELECT note FROM crlf WHERE name = 'Bob'").fetchone()[0],
            "world",
        )

    def test_column_names_with_spaces_are_quoted(self):
        conn, info = self.load("people.csv", "first name,age\nAda,36\n")
        self.assertEqual(info.columns[0].name, "first name")
        self.assertEqual(
            conn.execute('SELECT "first name" FROM people').fetchone()[0], "Ada"
        )

    def test_explicit_table_name_with_special_characters(self):
        path = self.write("data.csv", "a\n1\n")
        conn = connect()
        self.addCleanup(conn.close)
        load_csv(conn, "my table!", str(path))
        self.assertEqual(
            conn.execute('SELECT a FROM "my table!"').fetchone()[0], 1
        )

    def test_header_only_file_loads_with_zero_rows(self):
        conn, info = self.load("empty_data.csv", "a,b\n")
        self.assertEqual(info.row_count, 0)
        self.assertEqual([column.type for column in info.columns], ["TEXT", "TEXT"])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM empty_data").fetchone()[0], 0
        )

    def test_blank_lines_are_ignored(self):
        _conn, info = self.load("data.csv", "a,b\n1,2\n\n3,4\n\n")
        self.assertEqual(info.row_count, 2)

    def test_ragged_rows_raise_load_error(self):
        with self.assertRaises(LoadError) as caught:
            self.load("bad.csv", "a,b\n1,2\n3,4,5\n")
        self.assertIn("row 3", str(caught.exception))
        self.assertIn("expected 2", str(caught.exception))

    def test_missing_file_raises_load_error(self):
        conn = connect()
        self.addCleanup(conn.close)
        with self.assertRaises(LoadError) as caught:
            load_csv(conn, "missing", str(self.tmp / "does-not-exist.csv"))
        self.assertIn("file not found", str(caught.exception))

    def test_empty_file_raises_load_error(self):
        with self.assertRaises(LoadError) as caught:
            self.load("empty.csv", "   \n")
        self.assertIn("empty", str(caught.exception))

    def test_duplicate_table_raises_load_error(self):
        path = self.write("data.csv", "a\n1\n")
        conn = connect()
        self.addCleanup(conn.close)
        load_csv(conn, "data", str(path))
        with self.assertRaises(LoadError) as caught:
            load_csv(conn, "DATA", str(path))
        self.assertIn("already exists", str(caught.exception))

    def test_bom_is_stripped_from_header(self):
        path = self.write("bom.csv", "name,score\nAlice,10\n", encoding="utf-8-sig")
        conn = connect()
        self.addCleanup(conn.close)
        info = load_csv(conn, "bom", str(path))
        self.assertEqual(info.columns[0].name, "name")

    def test_custom_encoding(self):
        path = self.tmp / "latin.csv"
        path.write_bytes("name\nAndré\n".encode("latin-1"))
        conn = connect()
        self.addCleanup(conn.close)
        load_csv(conn, "latin", str(path), encoding="latin-1")
        self.assertEqual(
            conn.execute("SELECT name FROM latin").fetchone()[0], "André"
        )

    def test_get_schema_and_format(self):
        conn, _info = self.load(
            "people.csv", "id,name\n1,Alice\n2,Bob\n"
        )
        schemas = get_schema(conn)
        self.assertEqual(len(schemas), 1)
        self.assertEqual(schemas[0].name, "people")
        self.assertEqual(schemas[0].row_count, 2)
        self.assertEqual(
            [(column.name, column.type) for column in schemas[0].columns],
            [("id", "INTEGER"), ("name", "TEXT")],
        )
        text = format_schema(schemas)
        self.assertIn("Table: people (2 rows)", text)
        self.assertIn("id", text)
        self.assertIn("INTEGER", text)
        self.assertIn("TEXT", text)

    def test_format_schema_empty(self):
        self.assertEqual(format_schema([]), "No tables loaded.")


# ---------------------------------------------------------------------------
# Query execution
# ---------------------------------------------------------------------------


class QueryTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.conn = connect()
        self.addCleanup(self.conn.close)
        users = self.write(
            "users.csv",
            "id,name,age\n1,Alice,30\n2,Bob,25\n3,Carol,41\n",
        )
        orders = self.write(
            "orders.csv",
            "id,user_id,amount\n1,1,10.5\n2,1,20.0\n3,2,5.25\n",
        )
        load_csv(self.conn, "users", str(users))
        load_csv(self.conn, "orders", str(orders))

    def test_filter_order_and_limit(self):
        result = execute_query(
            self.conn,
            "SELECT name, age FROM users WHERE age >= 30 ORDER BY age DESC",
        )
        self.assertEqual(result.columns, ["name", "age"])
        self.assertEqual(result.rows, [("Carol", 41), ("Alice", 30)])

    def test_join(self):
        result = execute_query(
            self.conn,
            "SELECT u.name, o.amount FROM users u "
            "JOIN orders o ON o.user_id = u.id ORDER BY o.id",
        )
        self.assertEqual(
            result.rows, [("Alice", 10.5), ("Alice", 20.0), ("Bob", 5.25)]
        )

    def test_aggregation(self):
        result = execute_query(
            self.conn,
            "SELECT u.name, SUM(o.amount) AS total, COUNT(*) AS n "
            "FROM users u JOIN orders o ON o.user_id = u.id "
            "GROUP BY u.name ORDER BY total DESC",
        )
        self.assertEqual(result.columns, ["name", "total", "n"])
        self.assertEqual(result.rows[0], ("Alice", 30.5, 2))
        self.assertEqual(result.rows[1], ("Bob", 5.25, 1))
        self.assertAlmostEqual(
            self.conn.execute("SELECT AVG(amount) FROM orders").fetchone()[0],
            35.75 / 3,
        )

    def test_empty_query_raises(self):
        with self.assertRaises(QueryError) as caught:
            execute_query(self.conn, "   ")
        self.assertIn("empty", str(caught.exception))

    def test_invalid_sql_raises_query_error(self):
        with self.assertRaises(QueryError) as caught:
            execute_query(self.conn, "SELECT * FROM missing_table")
        self.assertIn("no such table", str(caught.exception))

    def test_non_select_statement_returns_empty_result(self):
        result = execute_query(self.conn, "CREATE TABLE scratch (x INTEGER)")
        self.assertEqual(result.columns, [])
        self.assertEqual(result.rows, [])


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------


class OutputFormatTests(unittest.TestCase):
    def test_table_format_is_aligned(self):
        text = format_table(["id", "name"], [(1, "Alice"), (2, "Bob")])
        self.assertEqual(
            text,
            "\n".join(
                [
                    "+----+-------+",
                    "| id | name  |",
                    "+----+-------+",
                    "|  1 | Alice |",
                    "|  2 | Bob   |",
                    "+----+-------+",
                ]
            ),
        )

    def test_table_renders_null_as_empty(self):
        text = format_table(["id", "note"], [(1, None)])
        self.assertEqual(
            text,
            "\n".join(
                [
                    "+----+------+",
                    "| id | note |",
                    "+----+------+",
                    "|  1 |      |",
                    "+----+------+",
                ]
            ),
        )

    def test_table_empty_result(self):
        text = format_table(["a", "b"], [])
        self.assertEqual(text, "+---+---+\n| a | b |\n+---+---+")

    def test_table_escapes_newlines_and_tabs(self):
        text = format_table(["text"], [("a\nb\tc",)])
        self.assertIn("a\\nb\\tc", text)

    def test_table_without_columns(self):
        self.assertEqual(format_table([], []), "")

    def test_csv_format_and_quoting(self):
        text = format_csv(
            ["id", "name"], [(1, "Alice"), (2, None), (3, 'a,b "quoted"')]
        )
        self.assertEqual(
            text,
            'id,name\n1,Alice\n2,\n3,"a,b ""quoted"""',
        )

    def test_json_format_preserves_types(self):
        text = format_json(["id", "name"], [(1, None), (2, "Zoë")])
        self.assertEqual(
            json.loads(text),
            [{"id": 1, "name": None}, {"id": 2, "name": "Zoë"}],
        )

    def test_jsonl_format(self):
        text = format_jsonl(["id", "name"], [(1, "Alice"), (2, "Bob")])
        lines = text.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]), {"id": 1, "name": "Alice"})
        self.assertEqual(json.loads(lines[1]), {"id": 2, "name": "Bob"})

    def test_markdown_format_and_escaping(self):
        text = format_markdown(
            ["c1", "c2"], [("a|b", "line1\nline2"), (None, "x\ty")]
        )
        self.assertEqual(
            text,
            "\n".join(
                [
                    "| c1 | c2 |",
                    "| --- | --- |",
                    "| a\\|b | line1<br>line2 |",
                    "|  | x y |",
                ]
            ),
        )

    def test_empty_results_across_formats(self):
        self.assertEqual(format_csv(["a"], []), "a")
        self.assertEqual(json.loads(format_json(["a"], [])), [])
        self.assertEqual(format_jsonl(["a"], []), "")
        self.assertEqual(
            format_markdown(["a"], []), "| a |\n| --- |"
        )

    def test_duplicate_json_columns_are_made_unique(self):
        parsed = json.loads(format_json(["a", "a"], [(1, 2)]))
        self.assertEqual(parsed, [{"a": 1, "a_2": 2}])

    def test_format_output_dispatches(self):
        rows = [(1, "Alice")]
        self.assertEqual(format_output("csv", ["id", "name"], rows), "id,name\n1,Alice")
        self.assertEqual(json.loads(format_output("json", ["id"], [(1,)])), [{"id": 1}])
        self.assertTrue(format_output("table", ["id"], rows).startswith("+"))
        self.assertIn("| id |", format_output("markdown", ["id"], rows))

    def test_invalid_format_raises(self):
        with self.assertRaises(ValueError):
            format_output("yaml", ["a"], [])


# ---------------------------------------------------------------------------
# CLI invocation
# ---------------------------------------------------------------------------


class CliTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.users = self.write(
            "users.csv",
            "id,name,age\n1,Alice,30\n2,Bob,25\n3,Carol,41\n",
        )
        self.orders = self.write(
            "orders.csv",
            "id,user_id,amount\n1,1,10.5\n2,1,20.0\n3,2,5.25\n",
        )

    def test_help(self):
        result = run_cli("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("usage:", result.stdout)
        self.assertIn("--query", result.stdout)
        self.assertIn("--schema", result.stdout)
        self.assertIn("--format", result.stdout)

    def test_version(self):
        result = run_cli("--version")
        self.assertEqual(result.returncode, 0)
        self.assertIn(__version__, result.stdout)

    def test_single_table_query(self):
        result = run_cli(
            self.users,
            "-q",
            "SELECT name FROM users WHERE age > 30 ORDER BY age",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Carol", result.stdout)
        self.assertNotIn("Alice", result.stdout)
        self.assertNotIn("Bob", result.stdout)

    def test_explicit_table_name(self):
        result = run_cli(
            "-t",
            "people=%s" % self.users,
            "-q",
            "SELECT COUNT(*) AS n FROM people",
            "--format",
            "json",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"n": 3}])

    def test_sanitized_auto_table_name(self):
        path = self.write("my data.csv", "value\n1\n2\n")
        result = run_cli(
            path, "-q", "SELECT SUM(value) AS total FROM my_data", "--format", "json"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"total": 3}])

    def test_join_and_aggregation(self):
        result = run_cli(
            self.users,
            self.orders,
            "-q",
            "SELECT u.name, SUM(o.amount) AS total "
            "FROM users u JOIN orders o ON o.user_id = u.id "
            "GROUP BY u.name ORDER BY total DESC",
            "--format",
            "json",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            [{"name": "Alice", "total": 30.5}, {"name": "Bob", "total": 5.25}],
        )

    def test_schema_flag(self):
        result = run_cli(self.users, "--schema")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Table: users (3 rows)", result.stdout)
        self.assertIn("id", result.stdout)
        self.assertIn("INTEGER", result.stdout)
        self.assertIn("TEXT", result.stdout)

    def test_all_output_formats(self):
        cases = {
            "table": lambda out: self.assertIn("| Alice |", out),
            "csv": lambda out: self.assertIn("Alice,30", out),
            "json": lambda out: self.assertEqual(
                json.loads(out), [{"name": "Alice", "age": 30}]
            ),
            "jsonl": lambda out: self.assertEqual(
                json.loads(out.strip()), {"name": "Alice", "age": 30}
            ),
            "markdown": lambda out: self.assertIn("| Alice | 30 |", out),
        }
        for fmt, check in cases.items():
            with self.subTest(format=fmt):
                result = run_cli(
                    self.users,
                    "-q",
                    "SELECT name, age FROM users WHERE id = 1",
                    "--format",
                    fmt,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                check(result.stdout)

    def test_no_infer_types(self):
        result = run_cli(
            self.users,
            "-q",
            "SELECT typeof(age) AS t FROM users WHERE id = 1",
            "--format",
            "json",
            "--no-infer-types",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"t": "text"}])

    def test_query_file(self):
        query = self.write(
            "query.sql", "SELECT name FROM users WHERE age = 25\n"
        )
        result = run_cli(
            self.users, "--query-file", query, "--format", "json"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"name": "Bob"}])

    def test_output_file(self):
        output = self.tmp / "out.json"
        result = run_cli(
            self.users,
            "-q",
            "SELECT COUNT(*) AS n FROM users",
            "--format",
            "json",
            "-o",
            output,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")), [{"n": 3}])
        self.assertTrue(output.read_text(encoding="utf-8").endswith("\n"))

    def test_tsv_auto_detection(self):
        path = self.write(
            "sales.tsv", "region\tamount\nnorth\t10\nsouth\t20\n"
        )
        result = run_cli(
            path,
            "-q",
            "SELECT SUM(amount) AS total FROM sales",
            "--format",
            "json",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"total": 30}])

    def test_explicit_delimiter(self):
        path = self.write(
            "data.txt", "name;score\nAlice;10\nBob;20\n"
        )
        result = run_cli(
            path,
            "--delimiter",
            ";",
            "-q",
            "SELECT COUNT(*) AS n FROM data",
            "--format",
            "json",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"n": 2}])

    def test_direct_main_call(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(self.users), "-q", "SELECT 1 AS n", "--format", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), [{"n": 1}])
        self.assertEqual(err.getvalue(), "")

    def test_direct_main_error_returns_one(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(self.tmp / "missing.csv"), "-q", "SELECT 1"])
        self.assertEqual(code, 1)
        self.assertIn("file not found", err.getvalue())


class CliErrorTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.data = self.write("data.csv", "a,b\n1,2\n")

    def test_no_input_files(self):
        result = run_cli("-q", "SELECT 1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("at least one CSV/TSV file", result.stderr)

    def test_no_query(self):
        result = run_cli(self.data)
        self.assertEqual(result.returncode, 2)
        self.assertIn("one of --query/-q", result.stderr)

    def test_missing_file(self):
        result = run_cli(self.tmp / "missing.csv", "-q", "SELECT 1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("file not found", result.stderr)

    def test_invalid_sql(self):
        result = run_cli(self.data, "-q", "SELECT * FROM nope")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no such table", result.stderr)

    def test_empty_query(self):
        result = run_cli(self.data, "-q", "")
        self.assertEqual(result.returncode, 1)
        self.assertIn("query is empty", result.stderr)

    def test_query_and_query_file_are_mutually_exclusive(self):
        query = self.write("q.sql", "SELECT 1")
        result = run_cli(self.data, "-q", "SELECT 1", "--query-file", query)
        self.assertEqual(result.returncode, 2)
        self.assertIn("either --query or --query-file", result.stderr)

    def test_schema_cannot_be_combined_with_query(self):
        result = run_cli(self.data, "--schema", "-q", "SELECT 1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--schema cannot be combined", result.stderr)

    def test_duplicate_table_names(self):
        result = run_cli(
            self.data,
            "-t",
            "data=%s" % self.data,
            "-q",
            "SELECT 1",
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("duplicate table name", result.stderr)

    def test_malformed_table_spec(self):
        result = run_cli("-t", "=whatever.csv", "-q", "SELECT 1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("table name cannot be empty", result.stderr)

    def test_invalid_delimiter(self):
        result = run_cli(self.data, "--delimiter", ";;", "-q", "SELECT 1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("single character", result.stderr)

    def test_unknown_format(self):
        result = run_cli(self.data, "-q", "SELECT 1", "--format", "yaml")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid choice", result.stderr)

    def test_missing_query_file(self):
        result = run_cli(
            self.data, "--query-file", self.tmp / "missing.sql"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("query file not found", result.stderr)

    def test_ragged_csv(self):
        bad = self.write("bad.csv", "a,b\n1,2\n3,4,5\n")
        result = run_cli(bad, "-q", "SELECT * FROM bad")
        self.assertEqual(result.returncode, 1)
        self.assertIn("row 3", result.stderr)
        self.assertIn("expected 2", result.stderr)

    def test_unwritable_output_path(self):
        result = run_cli(
            self.data,
            "-q",
            "SELECT * FROM data",
            "-o",
            self.tmp,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot write output file", result.stderr)


if __name__ == "__main__":
    unittest.main()
