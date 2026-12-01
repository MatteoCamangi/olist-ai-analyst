"""Read-only database access for the analyst agent: the run_sql tool.

The model writes the SQL, and in a hosted app the people who talk to it can steer that SQL, so every layer below
assumes the SQL is hostile. Each layer is enough on its own for the cases it covers:
1. DuckDB connection: read_only=True, enable_external_access=False, extension autoload and autoinstall off, a
   memory limit, 2 threads, a cap on spill files, a native execution timeout, then configuration locked before any
   model SQL runs. No writes, no file or network access, no ATTACH, no extension install, no SET.
2. Statement check: at most MAX_SQL_CHARS characters, exactly one statement, a SELECT starting with SELECT or WITH,
   and no call to getenv, current_setting or getvariable (DuckDB 2.0 has no getenv; current_setting would leak
   server paths; the names stay blocked in case a later DuckDB adds an environment reader).
3. Table check (sqlglot, fail closed): only real tables in the scope's schema (marts by default, raw for the raw
   scope), information_schema.tables and information_schema.columns, plus the query's own CTE names. Table functions
   (read_csv, read_text, range, ...) are rejected. The SQL of the models is never readable: information_schema.views,
   duckdb_views(), duckdb_tables() and the sqlite/pg catalog tables get MODEL_SQL_TEXT. In the raw scope every
   reference to information_schema.tables or .columns is rewritten to a subquery filtered to the raw schema, so the
   marts, staging and intermediate tables stay hidden (the marts scope runs the model's SQL verbatim).
4. Limits: 30 seconds per query (the query is interrupted; DuckDB's own max_execution_time fires a few seconds
   later as a backstop), 50 rows, MAX_COLUMNS columns, MAX_OUTPUT_CHARS characters, MAX_CELL_CHARS per cell.
5. Process backstop (Linux, best effort): DuckDB's memory_limit does not cover a single huge value built by one
   expression (repeat(), lpad(), range(), ... ignore it), so the address space of the process is capped at the
   memory limit plus ADDRESS_SPACE_HEADROOM. A value far past that fails as a normal query error. This bounds the
   damage, it does not forbid big values: one just under the cap still runs. A hosted app should also set a
   container memory limit.
6. Output hygiene: anything returned to the model has absolute paths replaced by <path> (errors only) and every
   string in `secrets` (the API key) replaced by [redacted] (everything).

run_sql never raises: every failure comes back to the model as text.
"""
import datetime as dt
import decimal
import os
import re
import threading
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp

ROOT = Path(__file__).resolve().parent.parent
DB_ENV = "OLIST_DB_PATH"


def db_path_from_env(env):
    """The database file: OLIST_DB_PATH when set and not empty (a relative path is resolved against the repo root), else
    warehouse.duckdb in the repo root. A hosted copy points it at the marts-only demo/warehouse.duckdb, which must keep
    the file name warehouse.duckdb because ALLOWED_CATALOGS names the catalog."""
    value = (env.get(DB_ENV) or "").strip()
    if not value:
        return ROOT / "warehouse.duckdb"
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


DB_PATH = db_path_from_env(os.environ)
DEFAULT_SCHEMA = "marts"
ALLOWED_SCHEMAS = ("marts", "information_schema")
SCOPES = {"marts": "marts", "raw": "raw"}  # scope -> the one data schema the agent may read
INFO_SCHEMA_TABLES = ("tables", "columns")  # the only information_schema views that can be read
MODEL_SQL_TEXT = "The SQL of the models is not readable."
MODEL_SQL_SOURCES = frozenset({  # in any schema, as a table or a table function; plus information_schema.views
    "duckdb_views", "duckdb_tables", "sqlite_master", "sqlite_schema", "sqlite_temp_master", "sqlite_temp_schema",
    "pg_views", "pg_tables", "pg_matviews"})
ALLOWED_CATALOGS = ("", "warehouse")
TIMEOUT_SECONDS = 30
NATIVE_TIMEOUT_MARGIN_SECONDS = 5  # DuckDB's max_execution_time = TIMEOUT_SECONDS + this (the interrupt comes first)
MAX_ROWS = 50
MAX_CELL_CHARS = 300
MAX_COLUMNS = 50          # the widest mart has 22 columns
MAX_OUTPUT_CHARS = 40_000  # the largest result seen on gold, dev traces and SELECT * LIMIT 50 is 14,872
MAX_SQL_CHARS = 20_000
THREADS = 2
DEFAULT_MEMORY_LIMIT = "2GiB"
MIN_MEMORY_BYTES = 64 * 2**20
ADDRESS_SPACE_HEADROOM = 2 * 2**30  # Python, DuckDB threads and the API client live outside memory_limit
DENIED_FUNCTIONS = frozenset({"getenv", "current_setting", "getvariable"})
REDACTED = "[redacted]"

_UNITS = {"kb": ("KB", 10**3), "mb": ("MB", 10**6), "gb": ("GB", 10**9), "tb": ("TB", 10**12),
          "kib": ("KiB", 2**10), "mib": ("MiB", 2**20), "gib": ("GiB", 2**30), "tib": ("TiB", 2**40)}
_MEMORY = re.compile(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]i?B)\s*", re.IGNORECASE)
_DENIED_CALL = re.compile(r"\b(" + "|".join(sorted(DENIED_FUNCTIONS)) + r")\b", re.IGNORECASE)
# An absolute path: /a/b or C:\a\b. Not preceded by a word character, dot, slash, colon or hyphen, so 1/0, a/b/c,
# 2018/08/21, N/A, https://host/x and a/ b are left alone.
_ABS_PATH = re.compile(r"(?<![\w./:-])(?:[A-Za-z]:\\(?:[^\\\s'\"<>|]+\\)*[^\\\s'\"<>|]*|/(?:[\w.~@+-]+/)+[\w.~@+-]*)")

TOOL = {
    "name": "run_sql",
    "description": (
        "Run one read-only DuckDB SQL query (SELECT or WITH ... SELECT) on the Olist warehouse and get the result "
        "as tab-separated text. Only the marts schema (fct_orders, fct_order_items, fct_order_sellers, "
        "dim_customers, dim_products; unqualified names resolve there) and information_schema can be read. "
        "At most 50 rows are returned, so aggregate or add LIMIT; a query is stopped after 30 seconds. "
        "Errors come back as text starting with ERROR."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {"sql": {"type": "string", "description": "One SELECT or WITH query."}},
        "required": ["sql"],
        "additionalProperties": False,
    },
}

RAW_TOOL = {
    **TOOL,
    "description": (
        "Run one read-only DuckDB SQL query (SELECT or WITH ... SELECT) on the Olist warehouse and get the result "
        "as tab-separated text. Only the raw schema (the source tables as loaded; unqualified names resolve there) "
        "and information_schema can be read. "
        "At most 50 rows are returned, so aggregate or add LIMIT; a query is stopped after 30 seconds. "
        "Errors come back as text starting with ERROR."
    ),
}

_ALLOWED_TEXT = "Only tables in the marts schema and information_schema can be read."
_RAW_ALLOWED_TEXT = "Only tables in the raw schema and information_schema can be read."


def tool_for(scope):
    """The run_sql tool definition the model sees in this scope."""
    return {"marts": TOOL, "raw": RAW_TOOL}[scope]
_COMMENTS = re.compile(r"(--[^\n]*)|(/\*.*?\*/)", re.DOTALL)


# -- configuration helpers ---------------------------------------------------------------------------------

def parse_memory_limit(value):
    """(text for DuckDB, bytes) for a value like 512MB, 2GiB or 1.5 GB. Raises ValueError (at least 64MiB)."""
    m = _MEMORY.fullmatch(str(value))
    if not m:
        raise ValueError(f"memory limit must look like 512MB or 2GiB, got {value!r}")
    unit, multiplier = _UNITS[m.group(2).lower()]
    size = int(float(m.group(1)) * multiplier)
    if size < MIN_MEMORY_BYTES:
        raise ValueError(f"memory limit must be at least 64MiB, got {value!r}")
    return f"{m.group(1)}{unit}", size


def cap_address_space(memory_bytes):
    """Best effort (Linux): cap the process address space at memory_bytes + ADDRESS_SPACE_HEADROOM. Returns the cap,
    or None where the platform does not allow it. Only the soft limit is set, and it is set again on each call."""
    try:
        import resource
        cap = memory_bytes + ADDRESS_SPACE_HEADROOM
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            cap = min(cap, hard)
        resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
        return cap
    except (ImportError, ValueError, OSError):
        return None


def redact(text, secrets):
    """text with every secret (such as the API key) replaced by [redacted]. Strings under 8 characters are ignored."""
    for secret in secrets or ():
        if secret and len(secret) >= 8:
            text = text.replace(secret, REDACTED)
    return text


def scrub_paths(text):
    """text with absolute paths (this repo, the home directory, anything that looks like /a/b or C:\\a\\b) as <path>."""
    for known in (str(ROOT), str(Path.home())):
        if len(known) > 3:
            text = text.replace(known, "<path>")
    return _ABS_PATH.sub("<path>", text)


def connect(db_path=DB_PATH, schema=DEFAULT_SCHEMA, memory_limit=DEFAULT_MEMORY_LIMIT):
    """The locked-down connection. Used by Sandbox; tests also use it directly to check layer 1 alone."""
    if schema not in SCOPES.values():
        raise ValueError(f"unknown schema {schema!r}")
    limit, _ = parse_memory_limit(memory_limit)
    # Every setting, the lock included, is part of the connection config, so the configuration is locked before the
    # first statement runs and every connection has it. Connections to the same file in one process share one
    # DuckDB instance and must use the same config: a different memory limit raises a ConnectionException.
    con = duckdb.connect(str(db_path), read_only=True, config={
        "enable_external_access": False,
        "autoload_known_extensions": False,
        "autoinstall_known_extensions": False,
        "memory_limit": limit,
        "max_temp_directory_size": limit,  # spill files may not grow past the memory limit
        "threads": THREADS,
        "max_execution_time": (TIMEOUT_SECONDS + NATIVE_TIMEOUT_MARGIN_SECONDS) * 1000,  # milliseconds
        "lock_configuration": True,
    })
    con.execute(f"USE {schema}")
    return con


class Sandbox:
    def __init__(self, db_path=DB_PATH, timeout=TIMEOUT_SECONDS, max_rows=MAX_ROWS, scope="marts",
                 memory_limit=DEFAULT_MEMORY_LIMIT, secrets=()):
        if scope not in SCOPES:
            raise ValueError(f"unknown scope {scope!r}")
        self.timeout = timeout
        self.max_rows = max_rows
        self.secrets = tuple(secrets)
        self.scope, self.schema = scope, SCOPES[scope]
        self.allowed_schemas = (self.schema, "information_schema")
        self.allowed_text = _ALLOWED_TEXT if scope == "marts" else _RAW_ALLOWED_TEXT
        self.tables_label = "Marts" if scope == "marts" else "Tables"
        self.memory_limit, memory_bytes = parse_memory_limit(memory_limit)
        self.address_space_cap = cap_address_space(memory_bytes)
        self.con = connect(db_path, self.schema, self.memory_limit)
        self.tables = {r[0].lower() for r in self.con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = ?", [self.schema]).fetchall()}

    def close(self):
        self.con.close()

    # -- checks ------------------------------------------------------------------------------------------

    def check(self, sql):
        """None when the query may run, else the error text for the model."""
        if not isinstance(sql, str) or not sql.strip():
            return "ERROR: empty query."
        if len(sql) > MAX_SQL_CHARS:
            return f"ERROR: the query has {len(sql):,} characters; the limit is {MAX_SQL_CHARS:,}. Send a shorter query."
        try:
            statements = self.con.extract_statements(sql)
        except duckdb.Error as e:
            return f"ERROR: the query does not parse, so it was rejected: {_one_line(e)} {self.allowed_text}"
        if len(statements) != 1:
            return f"ERROR: send exactly one statement (got {len(statements)})."
        first = _COMMENTS.sub(" ", sql).strip().split(None, 1)[0].upper().lstrip("(")
        if statements[0].type != duckdb.StatementType.SELECT or first not in ("SELECT", "WITH"):
            return "ERROR: only read-only SELECT or WITH ... SELECT queries are accepted."
        denied = _DENIED_CALL.search(sql)
        if denied:
            return f"ERROR: the function {denied.group(1).lower()} is not available."
        return self.check_tables(sql)

    def check_tables(self, sql):
        try:
            tree = sqlglot.parse_one(sql, read="duckdb")
        except Exception as e:  # sqlglot raises several error types; any of them means rejected
            return f"ERROR: the query could not be checked ({type(e).__name__}), so it was rejected. {self.allowed_text}"
        if tree is None:
            return f"ERROR: the query could not be checked, so it was rejected. {self.allowed_text}"
        cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        for table in tree.find_all(exp.Table):
            source, db = (getattr(table.this, "name", "") or "").lower(), table.db.lower()
            if source in MODEL_SQL_SOURCES or (db == "information_schema" and source == "views"):
                return f"ERROR: {MODEL_SQL_TEXT}"
            if db == "information_schema" and source not in INFO_SCHEMA_TABLES:
                return (f"ERROR: information_schema.{source} is not available. Only information_schema.tables and "
                        "information_schema.columns can be read.")
            if not isinstance(table.this, exp.Identifier):
                return f"ERROR: table functions such as {table.sql(dialect='duckdb')[:60]} are not allowed. {self.allowed_text}"
            name, schema, catalog = table.name.lower(), table.db.lower(), table.catalog.lower()
            if catalog not in ALLOWED_CATALOGS:
                return f"ERROR: database {table.catalog} is not available. {self.allowed_text}"
            if not schema:
                if name in cte_names or name in self.tables:
                    continue
                return f"ERROR: unknown table {table.name}. {self.allowed_text} {self.tables_label}: {', '.join(sorted(self.tables))}."
            if schema not in self.allowed_schemas:
                return f"ERROR: schema {table.db} is not available. {self.allowed_text}"
        return None

    # -- execution ---------------------------------------------------------------------------------------

    def prepare(self, sql):
        """(error, None) when the query is rejected, else (None, the SQL to run). The marts scope runs sql as sent;
        the raw scope filters information_schema.tables and .columns to the raw schema."""
        error = self.check(sql)
        if error or self.scope == "marts":
            return error, (None if error else sql)
        tree = sqlglot.parse_one(sql, read="duckdb")
        info = [t for t in tree.find_all(exp.Table)
                if t.db.lower() == "information_schema" and t.name.lower() in INFO_SCHEMA_TABLES]
        if not info:
            return None, sql

        def filtered(node):
            if isinstance(node, exp.Table) and node.db.lower() == "information_schema" \
                    and node.name.lower() in INFO_SCHEMA_TABLES:
                inner = sqlglot.parse_one(f"SELECT * FROM information_schema.{node.name.lower()} "
                                          f"WHERE table_schema = '{self.schema}'", read="duckdb")
                return exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(node.alias_or_name)))
            return node

        rewritten = tree.transform(filtered).sql(dialect="duckdb")
        error = self.check(rewritten)
        return (error, None) if error else (None, rewritten)

    def run_sql(self, sql):
        """The result as text, or a message starting with ERROR. Paths are scrubbed from errors and the secrets
        (the API key) from everything."""
        text = self._run(sql)
        if text.startswith("ERROR"):
            text = scrub_paths(text)
        return redact(text, self.secrets)

    def _run(self, sql):
        error, sql = self.prepare(sql)
        if error:
            return error
        timer = threading.Timer(self.timeout, self.con.interrupt)
        timer.start()
        try:
            cur = self.con.execute(sql)
            columns = [d[0] for d in cur.description]
            if len(columns) > MAX_COLUMNS:
                return (f"ERROR: the query returns {len(columns)} columns; at most {MAX_COLUMNS} can be returned. "
                        "Select only the columns you need.")
            rows = cur.fetchmany(self.max_rows + 1)
        except duckdb.InterruptException:
            return f"ERROR: query interrupted after {self.timeout:g} seconds. Simplify it or aggregate earlier."
        except duckdb.Error as e:
            return f"ERROR: {type(e).__name__}: {_one_line(e)}"
        except Exception as e:  # never let a query crash the agent
            return f"ERROR: {type(e).__name__}: {_one_line(e)}"
        finally:
            timer.cancel()
        return render(columns, rows, self.max_rows)


def render(columns, rows, max_rows, max_chars=MAX_OUTPUT_CHARS):
    truncated = len(rows) > max_rows
    rows = rows[:max_rows]
    lines = ["\t".join(columns)] + ["\t".join(_cell(v) for v in r) for r in rows]
    if not rows:
        lines.append("(0 rows)")
    elif truncated:
        lines.append(f"(truncated: showing the first {max_rows} rows; the query returned more. "
                     "Aggregate or add LIMIT.)")
    else:
        lines.append(f"({len(rows)} row{'s' if len(rows) != 1 else ''})")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n(output cut at {max_chars:,} characters. Select fewer columns or rows.)"
    return text


def _cell(v):
    if v is None:
        s = "NULL"
    elif isinstance(v, (dt.date, dt.datetime)):
        s = v.isoformat()
    elif isinstance(v, decimal.Decimal):
        s = format(v, "f")
    else:
        s = str(v)
    s = s.replace("\t", " ").replace("\n", " ")
    return s if len(s) <= MAX_CELL_CHARS else s[:MAX_CELL_CHARS] + "..."


def _one_line(e):
    return scrub_paths(" ".join(str(e).split()))[:500]
