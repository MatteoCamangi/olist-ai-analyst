"""Tests for scripts/export_demo_db.py on a tiny made-up warehouse (no real data, no API calls).

Run from the repo root:  python scripts/test_export_demo_db.py
"""
import sys
import tempfile
import traceback
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import export_demo_db as exp  # noqa: E402


def tiny_warehouse(path, extra_mart=False):
    con = duckdb.connect(str(path))
    con.execute("CREATE SCHEMA marts")
    con.execute("CREATE SCHEMA raw")
    con.execute("CREATE TABLE raw.orders AS SELECT 1 AS order_id")
    for i, t in enumerate(exp.TABLES):
        con.execute(f"CREATE TABLE marts.{t} AS SELECT range AS id, 'x' || range AS name, range * 1.5 AS value FROM range({i + 2})")
    if extra_mart:
        con.execute("CREATE TABLE marts.surprise AS SELECT 1 AS id")
    con.execute("CREATE VIEW marts.a_view AS SELECT 1 AS id") if extra_mart else None
    con.close()


def test_export_copies_only_the_five_marts_tables():
    with tempfile.TemporaryDirectory() as tmp:
        src, out = Path(tmp) / "src" / "warehouse.duckdb", Path(tmp) / "demo" / "warehouse.duckdb"
        src.parent.mkdir()
        tiny_warehouse(src)
        before = src.stat().st_mtime_ns
        counts = exp.export(src, out)
        assert counts == {t: i + 2 for i, t in enumerate(exp.TABLES)}
        con = duckdb.connect(str(out), read_only=True)
        assert con.execute("SELECT table_schema, table_name FROM information_schema.tables ORDER BY 2").fetchall() == \
            [("marts", t) for t in sorted(exp.TABLES)], "no raw, staging or intermediate objects"
        assert con.execute("SELECT current_database()").fetchone()[0] == "warehouse", "the catalog the sandbox allows"
        assert con.execute("SELECT count(*) FROM marts.fct_orders").fetchone()[0] == counts["fct_orders"]
        con.close()
        assert src.stat().st_mtime_ns == before, "the source is never written"
        assert not list(out.parent.glob("*.wal")) and not list(out.parent.glob("export_in_progress*")), "no leftovers"


def test_it_refuses_to_overwrite_without_the_flag_and_replaces_with_it():
    with tempfile.TemporaryDirectory() as tmp:
        src, out = Path(tmp) / "src" / "warehouse.duckdb", Path(tmp) / "demo" / "warehouse.duckdb"
        src.parent.mkdir()
        tiny_warehouse(src)
        exp.export(src, out)
        first = out.read_bytes()
        try:
            exp.export(src, out)
            raise AssertionError("it overwrote without --overwrite")
        except exp.ExportError as e:
            assert "--overwrite" in str(e)
        assert out.read_bytes() == first
        assert exp.export(src, out, overwrite=True)["fct_orders"] == 4
        assert exp.main(["--source", str(src), "--out", str(out)]) == 1 and exp.main(["--source", str(src), "--out", str(out), "--overwrite"]) == 0


def test_it_refuses_the_wrong_output_name_the_source_itself_and_a_changed_marts_schema():
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "warehouse.duckdb"
        tiny_warehouse(src)
        for bad_out, why in ((Path(tmp) / "olist_marts.duckdb", "named warehouse.duckdb"), (src, "source warehouse")):
            try:
                exp.export(src, bad_out, overwrite=True)
                raise AssertionError(f"accepted {bad_out.name}")
            except exp.ExportError as e:
                assert why in str(e), (why, str(e))
        assert duckdb.connect(str(src), read_only=True).execute("SELECT count(*) FROM marts.fct_orders").fetchone()[0] == 4
        extra = Path(tmp) / "extra" / "warehouse.duckdb"
        extra.parent.mkdir()
        tiny_warehouse(extra, extra_mart=True)
        try:
            exp.export(extra, Path(tmp) / "demo" / "warehouse.duckdb")
            raise AssertionError("exported a marts schema with an unexpected table")
        except exp.ExportError as e:
            assert "update TABLES" in str(e)
        assert not (Path(tmp) / "demo" / "warehouse.duckdb").exists() and not list((Path(tmp) / "demo").glob("*")), "nothing half-written"
        assert exp.main(["--source", str(Path(tmp) / "missing.duckdb"), "--out", str(Path(tmp) / "d" / "warehouse.duckdb")]) == 1


def test_it_never_writes_inside_data_or_to_the_repo_warehouse():
    for bad in (exp.ROOT / "data" / "raw" / "warehouse.duckdb", exp.ROOT / "warehouse.duckdb"):
        try:
            exp.export(exp.SOURCE, bad, overwrite=True)
            raise AssertionError(f"wrote {bad}")
        except exp.ExportError:
            pass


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
            print(f"       at line {traceback.extract_tb(exc.__traceback__)[-1].lineno}")
    print(f"\n{len(tests) - failed}/{len(tests)} tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
