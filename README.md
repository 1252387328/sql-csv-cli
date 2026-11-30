# sql-csv-cli

Query, join, filter, and aggregate local CSV/TSV files with plain SQL — no
database server, no third-party packages. Files are loaded into an in-memory
SQLite database (Python's standard-library `sqlite3`), queried, and rendered in
the terminal or exported.

```
$ sql-csv-cli users.csv orders.csv \
    -q "SELECT u.name, SUM(o.amount) AS total
        FROM users u JOIN orders o ON o.user_id = u.id
        GROUP BY u.name ORDER BY total DESC"

+-------+-------+
| name  | total |
+-------+-------+
| Alice |  30.5 |
| Bob   |  5.25 |
+-------+-------+
```

## Features

- **SQL over CSV/TSV** — full SQLite SQL, including `JOIN`, `GROUP BY`,
  subqueries, window functions, and CTEs.
- **Multiple files** — load any number of files; table names are derived from
  filenames or set explicitly with `-t name=path.csv`.
- **Automatic delimiter detection** — comma, tab, and semicolon are detected
  automatically; `--delimiter` forces a specific character.
- **Type inference** — columns are typed `INTEGER`, `REAL`, or `TEXT` from the
  data, so `SUM()`, `AVG()`, `ORDER BY`, and comparisons behave naturally.
  Use `--no-infer-types` to keep everything as `TEXT`.
- **Schema inspection** — `--schema` prints loaded tables and column types
  without running a query.
- **Five output formats** — aligned ASCII table (default), CSV, JSON, JSON
  Lines, and Markdown.
- **Query from a file** — `--query-file report.sql` for longer queries.
- **Write to a file** — `-o/--output results.json`.
- **Zero dependencies** — Python 3.9+ standard library only.

## Requirements

- Python 3.9 or newer.
- No third-party packages.

## Installation

Install from this directory:

```bash
pip install .
```

For development (editable install):

```bash
pip install -e .
```

You can also run the tool without installing it:

```bash
PYTHONPATH=. python3 -m sql_csv_cli.cli --help
```

After installation, the `sql-csv-cli` command is available:

```bash
sql-csv-cli --help
```

## Usage

```
sql-csv-cli [FILE ...] [-t NAME=PATH] (-q SQL | --query-file PATH | --schema)
            [--delimiter CHAR] [--no-infer-types] [--encoding ENCODING]
            [--format {table,csv,json,jsonl,markdown}] [-o PATH]
```

At least one input file is required. Provide it as a positional argument
(table name derived from the filename) or with `-t/--table`.

The table name for `users.csv` is `users`. Names are sanitized: characters
other than letters, digits, and underscores become `_`, runs of underscores are
collapsed, and a leading digit is prefixed with `_` (`2024 sales.csv` →
`_2024_sales`).

### Options

| Option | Description |
| --- | --- |
| `FILE ...` | CSV/TSV files to load. The table name is derived from each filename. |
| `-t, --table NAME=PATH` | Load `PATH` as table `NAME`. Repeatable. If `NAME=` is omitted, the name is derived from `PATH`. |
| `-q, --query SQL` | SQL query to execute. |
| `--query-file PATH` | Read SQL from a file instead of `--query`. |
| `--schema` | Print loaded table schemas and exit; no query is run. |
| `--delimiter CHAR` | Field delimiter for all inputs (`tab` and `\t` are accepted). Default: auto-detect. |
| `--no-infer-types` | Keep every column as `TEXT`. |
| `--encoding ENCODING` | Encoding for CSV/TSV and SQL files. Default: `utf-8-sig` (UTF-8 with optional BOM). |
| `--format FORMAT` | `table` (default), `csv`, `json`, `jsonl`, or `markdown`. |
| `-o, --output PATH` | Write output to `PATH` instead of stdout. |
| `--version` | Print the version. |
| `-h, --help` | Show help. |

## Examples

### Filter and sort

```bash
sql-csv-cli users.csv -q "SELECT name, age FROM users WHERE age >= 30 ORDER BY age DESC"
```

### Join two files

```bash
sql-csv-cli users.csv orders.csv -q "
  SELECT u.name, o.amount
  FROM users AS u
  JOIN orders AS o ON o.user_id = u.id
  ORDER BY o.amount DESC"
```

### Aggregate

```bash
sql-csv-cli orders.csv -q "
  SELECT user_id, COUNT(*) AS orders, ROUND(SUM(amount), 2) AS total
  FROM orders
  GROUP BY user_id
  HAVING total > 10
  ORDER BY total DESC"
```

### Explicit table names

Useful when filenames are not valid or convenient SQL identifiers, or when two
files share a stem:

```bash
sql-csv-cli \
  -t people=data/customers_export.csv \
  -t purchases=data/orders-2024.csv \
  -q "SELECT p.name, SUM(x.amount) FROM people p JOIN purchases x ON x.person_id = p.id GROUP BY p.name"
```

Table names are quoted internally, so names containing spaces or punctuation
work as long as you quote them in your SQL.

### TSV and semicolon-separated files

Delimiters are detected automatically:

```bash
sql-csv-cli sales.tsv -q "SELECT region, SUM(amount) FROM sales GROUP BY region"
```

Force a delimiter when detection is ambiguous:

```bash
sql-csv-cli export.txt --delimiter ';' -q "SELECT * FROM export LIMIT 5"
sql-csv-cli data.txt --delimiter tab -q "SELECT COUNT(*) FROM data"
```

### Inspect the schema

```bash
sql-csv-cli users.csv orders.csv --schema
```

```
Table: orders (3 rows)
  id       INTEGER
  user_id  INTEGER
  amount   REAL

Table: users (3 rows)
  id    INTEGER
  name  TEXT
  age   INTEGER
```

### Output formats

```bash
# Aligned ASCII table (default)
sql-csv-cli users.csv -q "SELECT * FROM users LIMIT 5"

# CSV
sql-csv-cli users.csv -q "SELECT * FROM users LIMIT 5" --format csv

# JSON array of objects
sql-csv-cli users.csv -q "SELECT * FROM users" --format json

# JSON Lines (one object per line)
sql-csv-cli users.csv -q "SELECT * FROM users" --format jsonl

# Markdown table
sql-csv-cli users.csv -q "SELECT * FROM users LIMIT 5" --format markdown
```

Write any format to a file:

```bash
sql-csv-cli users.csv -q "SELECT * FROM users" --format json -o users.json
```

### Query from a file

```bash
sql-csv-cli users.csv orders.csv --query-file reports/revenue.sql --format csv
```

### Keep all columns as text

Disable type inference when values such as ZIP codes or account numbers must be
preserved exactly:

```bash
sql-csv-cli accounts.csv --no-infer-types -q "SELECT * FROM accounts"
```

## Behavior notes

- **Everything is in memory.** Each invocation loads the files fresh into an
  in-memory SQLite database; nothing is written to disk except `--output`.
- **Header row required.** The first non-blank row is treated as the header.
  Empty header cells become `column_N`; duplicate header names (case
  insensitive) get `_2`, `_3`, ... suffixes.
- **Type inference** examines every non-empty value in a column. All integers →
  `INTEGER`; all numeric (including decimals and scientific notation) →
  `REAL`; anything else → `TEXT`. An empty column becomes `TEXT`. Integer
  values outside SQLite's signed 64-bit range are kept as `TEXT` so they are
  not truncated or rejected.
- **Empty cells become `NULL`.** This applies regardless of the inferred type;
  output formats render `NULL` as an empty cell, `null` in JSON, or an empty
  Markdown cell.
- **Blank lines are skipped.** Data rows must have the same number of fields as
  the header; ragged rows produce an error naming the offending row.
- **Delimiter detection** considers comma, tab, and semicolon. It looks for a
  delimiter that produces a consistent field count, uses `.tsv`/`.tab`
  extensions as a tie-breaker, and falls back to `csv.Sniffer`.
- **SQL dialect is SQLite.** All SQLite functions and operators are available;
  the query runs against the in-memory database only.
- **`--schema`** prints plain text and does not use `--format`.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success. |
| `1` | Runtime error: unreadable file, invalid CSV, SQL error, write failure. |
| `2` | Usage error: missing input/query, invalid option, duplicate table name. |

## Development

Run the test suite:

```bash
python3 -m unittest discover -s tests -v
```

Smoke test without installing:

```bash
PYTHONPATH=. python3 -m sql_csv_cli.cli --help
PYTHONPATH=. python3 -m sql_csv_cli.cli users.csv -q "SELECT * FROM users"
```

Project layout:

```
pyproject.toml
sql_csv_cli/
  __init__.py
  core.py       # parsing, loading, querying, formatting
  cli.py        # argument parsing and command entry point
tests/
  test_sql_csv_cli.py
```

## License

MIT — see [LICENSE](LICENSE).
