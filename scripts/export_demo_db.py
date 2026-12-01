"""Export the marts of warehouse.duckdb to demo/warehouse.duckdb: the five marts tables and nothing else.

Run from the repo root:  python scripts/export_demo_db.py            (add --overwrite to replace an existing demo file)

The hosted app points OLIST_DB_PATH at the output. The file must be called warehouse.duckdb: DuckDB names the catalog
after the file, and the sandbox only accepts the catalog "warehouse". The source is opened read-only, the output is
built next to its final place and moved into it only after every check passed, and nothing under data/ is touched.
"""
import argparse
import os
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "warehouse.duckdb"
OUT = ROOT / "demo" / "warehouse.duckdb"
SCHEMA = "marts"
TABLES = ("dim_customers", "dim_products", "fct_orders", "fct_order_items", "fct_order_sellers")


class ExportError(Exception):
    pass


def columns(con, db, table):
    return con.execute("SELECT column_name, data_type FROM information_schema.columns WHERE table_catalog = ? "
                       "AND table_schema = ? AND table_name = ? ORDER BY ordinal_position", [db, SCHEMA, table]).fetchall()


def export(source=SOURCE, out=OUT, overwrite=False):
    """Build out from the marts of source. Returns {table: rows}. Raises ExportError and leaves no half-written file."""
    source, out = Path(source).resolve(), Path(out).resolve()
    if out.name != "warehouse.duckdb":
        raise ExportError("the output must be named warehouse.duckdb (the sandbox only accepts the catalog 'warehouse')")
    if out == source or out == ROOT / "warehouse.duckdb":
        raise ExportError("the output is the source warehouse; refusing")
    if (ROOT / "data") in out.parents:
        raise ExportError("the output must not be inside data/")
    if out.exists() and not overwrite:
        raise ExportError(f"{out.relative_to(ROOT) if ROOT in out.parents else out} already exists; pass --overwrite to replace it")
    if not source.exists():
        raise ExportError(f"source {source.name} not found")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name("export_in_progress.duckdb")
    for leftover in (tmp, tmp.with_name(tmp.name + ".wal")):
        leftover.unlink(missing_ok=True)
    try:
        src = duckdb.connect(str(source), read_only=True)
        in_source = {r[0] for r in src.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = ? "
                                               "AND table_type = 'BASE TABLE'", [SCHEMA]).fetchall()}
        if in_source != set(TABLES):
            raise ExportError(f"the marts of the source are {sorted(in_source)}, expected {sorted(TABLES)}; update TABLES")
        src.close()
        con = duckdb.connect(str(tmp))
        con.execute(f"ATTACH '{source}' AS src (READ_ONLY)")
        con.execute(f"CREATE SCHEMA {SCHEMA}")
        for t in TABLES:
            con.execute(f"CREATE TABLE {SCHEMA}.{t} AS SELECT * FROM src.{SCHEMA}.{t}")
        con.execute("CHECKPOINT")
        counts = {}
        for t in TABLES:
            n_out = con.execute(f"SELECT count(*) FROM {SCHEMA}.{t}").fetchone()[0]
            n_src = con.execute(f"SELECT count(*) FROM src.{SCHEMA}.{t}").fetchone()[0]
            if n_out != n_src:
                raise ExportError(f"{t}: {n_out} rows exported, {n_src} in the source")
            if columns(con, tmp.stem, t) != columns(con, "src", t):
                raise ExportError(f"{t}: the columns differ from the source")
            counts[t] = n_out
        con.close()
        check = duckdb.connect(str(tmp), read_only=True)
        found = check.execute("SELECT table_schema, table_name FROM information_schema.tables ORDER BY 1, 2").fetchall()
        check.close()
        if found != [(SCHEMA, t) for t in sorted(TABLES)]:
            raise ExportError(f"the export holds {found}, expected only the five marts tables")
        os.replace(tmp, out)
    finally:
        for leftover in (tmp, tmp.with_name(tmp.name + ".wal")):
            leftover.unlink(missing_ok=True)
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--source", default=str(SOURCE))
    parser.add_argument("--out", default=str(OUT))
    parser.add_argument("--overwrite", action="store_true", help="replace the output if it exists")
    args = parser.parse_args(argv)
    try:
        counts = export(args.source, args.out, args.overwrite)
    except ExportError as exc:
        print(f"export_demo_db: {exc}", file=sys.stderr)
        return 1
    size = Path(args.out).stat().st_size / 1e6
    print(f"duckdb {duckdb.__version__}: wrote {args.out} ({size:.1f} MB)")
    for table, n in counts.items():
        print(f"  {SCHEMA}.{table}: {n:,} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
