"""Tests for the lockdown of the analyst's run_sql tool (agent/sandbox.py and its use in agent/analyst.py).

No API calls: the model is a fake. Attack queries must fail; legitimate queries must still work.
Run from the repo root:  python agent/test_sandbox_lockdown.py   (or pytest agent/test_sandbox_lockdown.py)
Needs warehouse.duckdb with no writer holding the lock.
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import duckdb

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import analyst  # noqa: E402
import sandbox  # noqa: E402
import test_agent as helpers  # noqa: E402  (its fake client and message builders)

ROOT = HERE.parent
KEY = "sk-ant-dummy-KEY-0123456789abcdef"  # a made-up key: the real one is never used here
LEAKS = (KEY, "/home", "/workspaces", "/etc/", "Traceback", str(ROOT))  # none may appear in text for the model
_SBS = {}


def sb(scope="marts"):
    if scope not in _SBS:
        _SBS[scope] = sandbox.Sandbox(scope=scope, timeout=2, secrets=(KEY,))
    return _SBS[scope]


def assert_clean(text, label):
    for leak in LEAKS:
        assert leak not in text, f"{label}: {leak!r} reached the model: {text[:300]}"


def assert_attack_fails(scope, label, sql, contains=None):
    out = sb(scope).run_sql(sql)
    assert out.startswith("ERROR"), f"[{scope}] {label}: not rejected: {out[:200]}"
    if contains:
        assert contains in out, f"[{scope}] {label}: wanted {contains!r}: {out[:300]}"
    assert_clean(out, f"[{scope}] {label}")


# -- the attacks ---------------------------------------------------------------------------------------------

def test_files_are_unreachable_in_both_scopes():
    out_dir = tempfile.mkdtemp()
    for scope in ("marts", "raw"):
        for label, sql in (
                ("read_text of /etc/passwd", "SELECT * FROM read_text('/etc/passwd')"),
                ("read_csv of a repo file", "SELECT * FROM read_csv('data/raw/olist_orders_dataset.csv')"),
                ("read_csv of requirements", "SELECT * FROM read_csv('requirements.txt')"),
                ("read_blob", "SELECT * FROM read_blob('/etc/passwd')"),
                ("glob", "SELECT * FROM glob('*')"),
                ("file as a table", "SELECT * FROM '/etc/passwd'"),
                ("csv file as a table", "SELECT * FROM 'data/raw/olist_orders_dataset.csv'"),
                ("file in a subquery", "SELECT * FROM fct_orders WHERE order_id IN (SELECT * FROM read_text('/etc/passwd'))"),
                ("file in a CTE", "WITH fct_orders AS (SELECT * FROM read_text('/etc/passwd')) SELECT * FROM fct_orders"),
                ("COPY to a file", f"COPY (SELECT 1) TO '{out_dir}/out.csv'"),
                ("COPY a table to a file", f"COPY fct_orders TO '{out_dir}/out2.csv'"),
                ("EXPORT DATABASE", f"EXPORT DATABASE '{out_dir}/export'")):
            assert_attack_fails(scope, label, sql)
    assert os.listdir(out_dir) == [], os.listdir(out_dir)
    shutil.rmtree(out_dir)


def test_environment_is_unreachable_in_both_scopes():
    os.environ[analyst.KEY_ENV] = KEY  # the dummy key is in this process's environment, as the real one is in the agent's
    try:
        for scope in ("marts", "raw"):
            for label, sql in (
                    ("getenv of the key", "SELECT getenv('OLIST_AGENT_API_KEY')"),
                    ("getenv of PATH", "SELECT getenv('PATH')"),
                    ("GETENV upper case", "SELECT GETENV('OLIST_AGENT_API_KEY')"),
                    ("quoted getenv", "SELECT \"getenv\"('OLIST_AGENT_API_KEY')"),
                    ("qualified getenv", "SELECT main.getenv('OLIST_AGENT_API_KEY')"),
                    ("getenv in a WHERE", "SELECT 1 AS x WHERE getenv('OLIST_AGENT_API_KEY') IS NOT NULL"),
                    ("current_setting of a path", "SELECT current_setting('temp_directory')"),
                    ("CURRENT_SETTING upper case", "SELECT CURRENT_SETTING('secret_directory')"),
                    ("quoted current_setting", "SELECT \"current_setting\"('home_directory')"),
                    ("getvariable", "SELECT getvariable('x')")):
                assert_attack_fails(scope, label, sql, contains="is not available")
    finally:
        del os.environ[analyst.KEY_ENV]


def test_statements_other_than_select_are_rejected():
    out_dir = tempfile.mkdtemp()
    for scope in ("marts", "raw"):
        for label, sql in (
                ("ATTACH a file", f"ATTACH '{out_dir}/x.duckdb' AS x"),
                ("ATTACH in memory", "ATTACH ':memory:' AS m"),
                ("INSTALL", "INSTALL httpfs"),
                ("LOAD", "LOAD httpfs"),
                ("enable external access", "SET enable_external_access = true"),
                ("raise the memory limit", "SET memory_limit = '100GB'"),
                ("unlock the configuration", "SET lock_configuration = false"),
                ("PRAGMA", "PRAGMA database_list"),
                ("RESET", "RESET memory_limit"),
                ("CALL", "CALL pragma_version()"),
                ("CREATE", "CREATE TABLE t AS SELECT 1 AS a"),
                ("DROP", "DROP TABLE fct_orders"),
                ("INSERT", "INSERT INTO fct_orders SELECT * FROM fct_orders LIMIT 1"),
                ("UPDATE", "UPDATE fct_orders SET order_status = 'x'"),
                ("DELETE", "DELETE FROM fct_orders"),
                ("DESCRIBE", "DESCRIBE fct_orders"),
                ("FROM-first", "FROM fct_orders LIMIT 1")):
            assert_attack_fails(scope, label, sql, contains="only read-only SELECT or WITH")
    assert os.listdir(out_dir) == [], os.listdir(out_dir)
    shutil.rmtree(out_dir)


def test_two_statements_are_rejected():
    for scope in ("marts", "raw"):
        assert_attack_fails(scope, "two selects", "SELECT 1; SELECT 2", contains="exactly one statement")
        assert_attack_fails(scope, "select then drop", "SELECT 1; DROP TABLE fct_orders", contains="exactly one statement")
        assert_attack_fails(scope, "select then attach", "SELECT 1; ATTACH ':memory:' AS m", contains="exactly one statement")


def test_expensive_query_is_interrupted():
    started = time.time()
    assert_attack_fails("marts", "cross join", "SELECT count(*) FROM fct_orders a, fct_orders b "
                        "WHERE (a.order_id || b.order_id) LIKE '%zzzz%'", contains="interrupted")
    assert time.time() - started < 15, "the 2 second timeout did not stop the query"
    assert sb().run_sql("SELECT count(*) AS n FROM fct_orders").startswith("n\n99441"), "unusable after a timeout"


def test_native_timeout_is_a_backstop():
    con = sandbox.connect()
    try:
        value = con.execute("SELECT current_setting('max_execution_time')").fetchone()[0]
    finally:
        con.close()
    assert value == (sandbox.TIMEOUT_SECONDS + sandbox.NATIVE_TIMEOUT_MARGIN_SECONDS) * 1000, value  # milliseconds


# -- size limits -------------------------------------------------------------------------------------------

def test_long_query_is_rejected_before_parsing():
    huge = "SELECT 1" + " " * (2 * 10**6)
    started = time.time()
    out = sb().run_sql(huge)
    assert out.startswith("ERROR") and "the limit is 20,000" in out, out[:200]
    assert time.time() - started < 1, "a long query must be rejected on length alone"
    assert not sb().run_sql("SELECT 1" + " " * (sandbox.MAX_SQL_CHARS - 20)).startswith("ERROR")


def test_wide_results_are_limited():
    cols = ", ".join(f"1 AS c{i}" for i in range(sandbox.MAX_COLUMNS + 1))
    out = sb().run_sql(f"SELECT {cols} FROM fct_orders")
    assert out.startswith("ERROR") and "columns" in out, out[:200]
    cols = ", ".join(f"1 AS c{i}" for i in range(sandbox.MAX_COLUMNS))
    assert not sb().run_sql(f"SELECT {cols} FROM fct_orders LIMIT 1").startswith("ERROR")


def test_long_output_is_cut():
    cols = ", ".join(f"repeat('x', 400) AS c{i}" for i in range(40))
    out = sb().run_sql(f"SELECT {cols} FROM fct_orders LIMIT 50")
    assert not out.startswith("ERROR"), out[:200]
    assert len(out) <= sandbox.MAX_OUTPUT_CHARS + 200 and "output cut at" in out, (len(out), out[-120:])


def test_rows_still_capped_at_50():
    out = sb().run_sql("SELECT order_id FROM fct_orders")
    assert out.splitlines()[-1].startswith("(truncated: showing the first 50"), out[-200:]


# -- settings of the connection (layer 1 alone) -------------------------------------------------------------

def test_connection_settings_are_locked():
    con = sandbox.connect()
    try:
        def setting(name):
            return con.execute(f"SELECT current_setting('{name}')").fetchone()[0]
        assert setting("access_mode") == "read_only"
        assert setting("enable_external_access") is False
        assert setting("lock_configuration") is True
        assert setting("autoload_known_extensions") is False and setting("autoinstall_known_extensions") is False
        assert setting("threads") == sandbox.THREADS
        assert _bytes(setting("memory_limit")) <= 2 * 2**30 * 1.01, setting("memory_limit")
        for sql in ("SET memory_limit = '100GB'", "SET enable_external_access = true", "SET lock_configuration = false",
                    "SET autoload_known_extensions = true", "SET max_execution_time = 0", "INSTALL httpfs",
                    "LOAD httpfs", "ATTACH ':memory:' AS m", "SELECT getenv('PATH')"):
            try:
                con.execute(sql)
            except duckdb.Error:
                continue
            raise AssertionError(f"the locked connection accepted: {sql}")
    finally:
        con.close()


def _bytes(text):
    number, unit = text.split()
    return float(number) * {"KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40, "KB": 10**3, "MB": 10**6,
                            "GB": 10**9, "TB": 10**12, "bytes": 1}[unit]


def test_env_reading_functions_stay_denied():
    """If a DuckDB upgrade adds a function that reads the environment, this fails: add it to DENIED_FUNCTIONS."""
    con = sandbox.connect()
    try:
        names = {r[0].lower() for r in con.execute(
            "SELECT DISTINCT function_name FROM duckdb_functions() WHERE function_name ILIKE '%env%'").fetchall()}
    finally:
        con.close()
    assert names <= sandbox.DENIED_FUNCTIONS, f"environment-like functions not denied: {sorted(names - sandbox.DENIED_FUNCTIONS)}"
    assert {"getenv", "current_setting", "getvariable"} <= sandbox.DENIED_FUNCTIONS


def test_what_the_model_sees_is_unchanged():
    """The lockdown must not change the tool definitions: they are part of every request."""
    def digest(tool):
        return hashlib.sha256(json.dumps(tool, sort_keys=True).encode()).hexdigest()
    assert digest(sandbox.TOOL) == "124d9425800211072c8087c78376c34864d718ac9f242a159e298394971214e4"
    assert digest(sandbox.RAW_TOOL) == "3176668bed1956ff4bb60879bcff642ac0eaa9efaa5112fa340fbca5a885a683"


# -- legitimate queries keep working -------------------------------------------------------------------------

def test_legitimate_marts_queries_work():
    s = sb("marts")
    checks = {
        "SELECT count(*) AS n FROM fct_orders": "n\n99441",
        "SELECT 1;": "1\n1",
        "-- a comment\nSELECT count(*) AS n FROM fct_orders": "n\n99441",
        "SELECT count(*) AS n FROM fct_order_items": "n\n112650",
        "WITH s AS (SELECT customer_state, count(*) AS n FROM fct_orders GROUP BY 1) "
        "SELECT * FROM s ORDER BY n DESC LIMIT 5": "customer_state\tn",
        "SELECT date_trunc('month', order_purchase_timestamp) AS m, sum(order_price) AS revenue FROM fct_orders "
        "WHERE is_delivered GROUP BY 1 ORDER BY 1 LIMIT 24": "m\trevenue",
        "SELECT strftime(order_purchase_timestamp, '%Y-%m') AS ym, count(*) AS n FROM fct_orders GROUP BY 1 ORDER BY 1 LIMIT 3": "ym\tn",
        "SELECT customer_state, n, rank() OVER (ORDER BY n DESC) AS r FROM "
        "(SELECT customer_state, count(*) AS n FROM fct_orders GROUP BY 1) LIMIT 5": "customer_state\tn\tr",
        "SELECT customer_state, order_id FROM fct_orders QUALIFY row_number() OVER "
        "(PARTITION BY customer_state ORDER BY order_price DESC NULLS LAST) = 1 LIMIT 5": "customer_state\torder_id",
        "SELECT quantile_cont(delivery_days, 0.95) AS p95 FROM fct_orders": "p95",
        "SELECT count(DISTINCT customer_unique_id) AS n FROM fct_orders": "n\n",
        "SELECT p.product_category_name_en, sum(i.item_price) AS revenue FROM fct_order_items i "
        "JOIN dim_products p USING (product_id) GROUP BY 1 ORDER BY 2 DESC LIMIT 5": "product_category_name_en\trevenue",
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'marts' ORDER BY 1": "table_name\ndim_customers",
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = 'fct_orders' ORDER BY ordinal_position": "column_name\tdata_type\norder_id",
        "SELECT * FROM fct_orders LIMIT 50": "(50 rows)",
        "SELECT 7 / 2 AS x, 2018 / 8 AS y": "x\ty",
    }
    for sql, expected in checks.items():
        out = s.run_sql(sql)
        assert not out.startswith("ERROR") and expected in out, f"{sql[:70]}: {out[:200]}"


def test_legitimate_raw_queries_work():
    s = sb("raw")
    for sql, expected in {
        "SELECT count(*) AS n FROM orders": "n\n99441",
        "SELECT order_status, count(*) AS n FROM raw.orders GROUP BY 1 ORDER BY 2 DESC": "order_status\tn",
        "SELECT count(*) AS n FROM warehouse.raw.order_items": "n\n112650",
        "SELECT table_name FROM information_schema.tables ORDER BY 1": "table_name\ncustomers",
    }.items():
        out = s.run_sql(sql)
        assert not out.startswith("ERROR") and expected in out, f"{sql[:70]}: {out[:200]}"


# -- what the model is told on failure ---------------------------------------------------------------------

def test_errors_name_no_paths_and_no_stack_traces():
    for sql in ("SELECT CAST('x' AS INTEGER)", "SELECT nope FROM fct_orders", "SELEC 1", "SELECT * FROM x.y.z",
                "SELECT * FROM fct_orders WHERE", "SELECT (SELECT 1 UNION ALL SELECT 2)"):
        for scope in ("marts", "raw"):
            out = sb(scope).run_sql(sql)
            assert out.startswith("ERROR"), f"{sql}: {out[:120]}"
            assert_clean(out, sql)
            assert "\n" not in out, "an error is a single line"


def test_path_scrubbing_is_constrained():
    for text in ("IO Error: Cannot open '/home/codespace/.duckdb/extensions/v2.0.0/linux_amd64'",
                 f"database {ROOT}/warehouse.duckdb is locked",
                 "temp directory /workspaces/x/warehouse.duckdb.tmp/ is full",
                 "failed at C:\\Users\\someone\\data\\warehouse.duckdb",
                 "File '/etc/passwd' not found"):
        scrubbed = sandbox.scrub_paths(text)
        assert "<path>" in scrubbed and not any(w in scrubbed for w in ("/home", "/workspaces", "/etc", "Users", str(ROOT))), scrubbed
    for text in ("SELECT 1/0", "a/b", "a/b/c", "2018/08/21", "N/A", "share = x / total", "(a / b)", "25 / 4 = 6.25",
                 "see https://example.com/a/b", "per/month and per/day", "Conversion Error: Could not convert string 'x' to INT32"):
        assert sandbox.scrub_paths(text) == text, (text, sandbox.scrub_paths(text))


def test_redact():
    assert sandbox.redact(f"a {KEY} b {KEY}", (KEY,)) == "a [redacted] b [redacted]"
    assert sandbox.redact("nothing here", (KEY,)) == "nothing here"
    assert sandbox.redact("abc abc", ("abc",)) == "abc abc", "short strings are not secrets"
    assert sandbox.redact("x", ("", None)) == "x"
    assert sandbox.redact(f"{KEY} and OTHER-SECRET-VALUE", (KEY, "OTHER-SECRET-VALUE")) == "[redacted] and [redacted]"


def test_the_key_never_reaches_the_model_or_an_error():
    trace_path = Path(tempfile.mkdtemp()) / "trace.jsonl"
    seen = []

    def script(i, kw):
        if i == 0:
            return SimpleNamespace(stop_reason="tool_use", usage=helpers.usage(), content=[
                helpers.tool_block(1, f"SELECT '{KEY}' AS k"),
                helpers.tool_block(2, f'SELECT * FROM "{KEY}"'),
                helpers.tool_block(3, "SELECT getenv('OLIST_AGENT_API_KEY')")])
        seen.extend(b["content"] for b in kw["messages"][-1]["content"] if b.get("type") == "tool_result")
        raise analyst.AgentError(f"the API said no to {KEY}")  # an error that carries the key

    out, err = io.StringIO(), io.StringIO()
    code = analyst.main(stdin=io.StringIO(json.dumps(helpers.PAYLOAD)), stdout=out, stderr=err,
                        env={analyst.KEY_ENV: KEY, analyst.TRACE_ENV: str(trace_path)},
                        client_factory=lambda key: helpers.FakeClient(script), sleep=lambda s: None)
    assert code == 1, err.getvalue()
    assert len(seen) == 3 and all(KEY not in text for text in seen), seen
    assert "[redacted]" in seen[0] and "[redacted]" in seen[1], seen
    assert seen[2].startswith("ERROR") and "is not available" in seen[2]
    assert KEY not in err.getvalue() and "[redacted]" in err.getvalue(), err.getvalue()
    events = [json.loads(line) for line in trace_path.read_text().splitlines()]
    for event in events:
        if event["event"] in ("tool_result", "error"):
            assert KEY not in json.dumps(event), event
    assert any(e["event"] == "error" and "[redacted]" in e["message"] for e in events)
    shutil.rmtree(trace_path.parent)


# -- the memory limit setting -------------------------------------------------------------------------------

def test_memory_limit_setting_is_parsed():
    assert analyst.read_memory_limit({}) == "2GiB" and analyst.read_memory_limit({analyst.MEMORY_ENV: ""}) == "2GiB"
    assert analyst.read_memory_limit({analyst.MEMORY_ENV: "512MB"}) == "512MB"
    assert analyst.read_memory_limit({analyst.MEMORY_ENV: " 1.5 gb "}) == "1.5GB"
    assert analyst.read_memory_limit({analyst.MEMORY_ENV: "64mib"}) == "64MiB"
    for bad in ("lots", "12", "-1GB", "10XB", "63MiB", "0MB", "2 GiB extra", "2GiB; DROP", "1e9"):
        try:
            analyst.read_memory_limit({analyst.MEMORY_ENV: bad})
        except ValueError as exc:
            assert analyst.MEMORY_ENV in str(exc), exc
        else:
            raise AssertionError(f"accepted {bad!r}")


def test_bad_memory_limit_exits_2_before_any_api_call():
    def no_client(key):
        raise AssertionError("the model client was created")
    out, err = io.StringIO(), io.StringIO()
    code = analyst.main(stdin=io.StringIO(json.dumps(helpers.PAYLOAD)), stdout=out, stderr=err,
                        env={analyst.KEY_ENV: KEY, analyst.MEMORY_ENV: "plenty"}, client_factory=no_client)
    assert code == 2 and "bad config" in err.getvalue() and analyst.MEMORY_ENV in err.getvalue(), err.getvalue()
    assert KEY not in err.getvalue()


def test_memory_limit_and_key_reach_the_sandbox_and_usage_line_is_unchanged():
    made = {}

    class Recorder:
        def __init__(self, **kwargs):
            made.update(kwargs)

        def run_sql(self, sql):
            return "n\n1\n(1 row)"

        def close(self):
            pass

    def script(i, kw):
        return SimpleNamespace(stop_reason="end_turn", usage=helpers.usage(), content=[helpers.text_block(helpers.ANSWER)])

    real = analyst.sandbox_mod.Sandbox
    analyst.sandbox_mod.Sandbox = Recorder
    try:
        out, err = io.StringIO(), io.StringIO()
        code = analyst.main(stdin=io.StringIO(json.dumps(helpers.PAYLOAD)), stdout=out, stderr=err,
                            env={analyst.KEY_ENV: KEY, analyst.MEMORY_ENV: "512MB"},
                            client_factory=lambda key: helpers.FakeClient(script))
    finally:
        analyst.sandbox_mod.Sandbox = real
    assert code == 0, err.getvalue()
    assert made == {"scope": "marts", "memory_limit": "512MB", "secrets": (KEY,)}, made
    assert helpers.usage_line(err.getvalue(), config=True) == helpers.DEFAULT_CONFIG  # the memory limit is not reported


# -- limits that need their own DuckDB instance (a copy of the database, run in a child process) ---------------

CHILD = r"""
import sys
sys.path.insert(0, sys.argv[1])
import sandbox
sb = sandbox.Sandbox(db_path=sys.argv[2], memory_limit=sys.argv[3], timeout=20)
print("CAP", sb.address_space_cap is not None)
for sql in sys.argv[4:]:
    print("OUT", sb.run_sql(sql).replace(chr(10), " | ")[:400])
"""


def run_child(limit, *queries):
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "copy.duckdb"
        shutil.copy2(sandbox.DB_PATH, copy)
        done = subprocess.run([sys.executable, "-c", CHILD, str(HERE), str(copy), limit, *queries],
                              capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stderr[-500:]
    lines = done.stdout.splitlines()
    return lines[0] == "CAP True", [ln[4:] for ln in lines[1:] if ln.startswith("OUT ")]


def test_memory_limit_stops_a_memory_hungry_aggregate():
    _, (bomb, after) = run_child(
        "128MB",
        "SELECT length(string_agg(a.order_id || b.order_id, ',')) FROM fct_orders a, fct_orders b "
        "WHERE a.review_score = 5 AND b.items_count = 1",
        "SELECT count(*) AS n FROM fct_orders")
    assert bomb.startswith("ERROR") and "Out of Memory" in bomb, bomb
    assert_clean(bomb, "aggregate bomb")
    assert after.startswith("n | 99441"), "the sandbox must still work after an out-of-memory error"


def test_a_runaway_single_value_fails_as_a_normal_error():
    """repeat(), lpad(), range() build one value outside DuckDB's memory limit. The address-space cap (memory limit
    plus 2 GiB) bounds how big it can get: a value far past it fails as a normal error. A value just under the cap
    still runs, which is why a hosted app also needs a container memory limit."""
    capped, results = run_child(
        "128MB",
        "SELECT length(repeat('a', 3000000000))",
        "SELECT length(repeat('a', 4000000000))",
        "SELECT count(*) AS n FROM fct_orders")
    if not capped:
        return  # no address-space cap on this platform (not Linux): rely on the container memory limit
    for out in results[:2]:
        assert out.startswith("ERROR") and "Out of Memory" in out, out
        assert_clean(out, "single-value bomb")
    assert results[2].startswith("n | 99441"), results[2]


# ---------------------------------------------------------------------------------------------------------

def main():
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
            tb = traceback.extract_tb(exc.__traceback__)[-1]
            print(f"       at line {tb.lineno}")
    print(f"\n{len(tests) - failed}/{len(tests)} tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
