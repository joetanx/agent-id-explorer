#!/usr/bin/env python3
"""
Port the official MySQL `world` sample database to a PostgreSQL-compatible SQL file.

Usage:
    # Download official MySQL world-db.zip and generate ./world.sql
    python3 world-db-port.py

    # Convert an already-downloaded MySQL world.sql file
    python3 world-db-port.py --input /path/to/mysql-world.sql --output world.sql
"""

from __future__ import annotations

import argparse
import io
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

MYSQL_WORLD_ZIP_URL = "https://downloads.mysql.com/docs/world-db.zip"


def download_mysql_world_sql(url: str = MYSQL_WORLD_ZIP_URL) -> str:
    """Download the official MySQL world-db.zip archive and return world.sql text."""
    print(f"Downloading {url} ...", file=sys.stderr)
    with urllib.request.urlopen(url, timeout=60) as resp:
        data = resp.read()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            if name.endswith("world.sql"):
                return zf.read(name).decode("utf-8")
    raise FileNotFoundError("world.sql not found inside downloaded archive")


def unescape_mysql_string_literals(sql: str) -> str:
    """Convert MySQL backslash escapes inside single-quoted string literals to standard SQL."""
    out: list[str] = []
    in_string = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if not in_string:
            if ch == "'":
                in_string = True
            out.append(ch)
            i += 1
        else:
            if ch == "\\" and i + 1 < n:
                nxt = sql[i + 1]
                if nxt == "'":
                    out.append("''")
                elif nxt == '"':
                    out.append('"')
                elif nxt == "\\":
                    out.append("\\")
                elif nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                else:
                    out.append(nxt)
                i += 2
            elif ch == "'":
                # Preserve already-doubled single quotes
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("''")
                    i += 2
                else:
                    in_string = False
                    out.append("'")
                    i += 1
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def convert_create_table(
    table_name: str, body_lines: list[str]
) -> tuple[str, list[str], list[str]]:
    """
    Convert a MySQL CREATE TABLE block into PostgreSQL DDL.

    Returns (create_table_sql, index_statements, foreign_key_alter_statements).
    """
    col_defs: list[str] = []
    indexes: list[str] = []
    fk_alters: list[str] = []

    for raw_line in body_lines:
        line = raw_line.strip().rstrip(",")
        if not line:
            continue

        # Secondary index: KEY `CountryCode` (`CountryCode`)
        key_match = re.match(r"^KEY\s+`([^`]+)`\s*\((.+)\)$", line, re.IGNORECASE)
        if key_match:
            idx_name = key_match.group(1).lower()
            cols = re.sub(r"`([^`]+)`", lambda m: m.group(1).lower(), key_match.group(2))
            indexes.append(
                f"CREATE INDEX idx_{table_name}_{idx_name} ON {table_name} ({cols});"
            )
            continue

        # Foreign key constraint: defer as ALTER TABLE so load order is always safe
        fk_match = re.match(
            r"^CONSTRAINT\s+`([^`]+)`\s+FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+`([^`]+)`\s*\(([^)]+)\)(.*)$",
            line,
            re.IGNORECASE,
        )
        if fk_match:
            cname = fk_match.group(1).lower()
            src_cols = re.sub(r"`([^`]+)`", lambda m: m.group(1).lower(), fk_match.group(2))
            ref_table = fk_match.group(3).lower()
            ref_cols = re.sub(r"`([^`]+)`", lambda m: m.group(1).lower(), fk_match.group(4))
            tail = fk_match.group(5).strip()
            alter = (
                f"ALTER TABLE {table_name} ADD CONSTRAINT {cname} "
                f"FOREIGN KEY ({src_cols}) REFERENCES {ref_table} ({ref_cols})"
            )
            if tail:
                alter += f" {tail}"
            fk_alters.append(alter + ";")
            continue

        # Primary key
        pk_match = re.match(r"^PRIMARY\s+KEY\s*\((.+)\)$", line, re.IGNORECASE)
        if pk_match:
            cols = re.sub(r"`([^`]+)`", lambda m: m.group(1).lower(), pk_match.group(1))
            col_defs.append(f"  PRIMARY KEY ({cols})")
            continue

        # Column definition
        col_match = re.match(r"^`([^`]+)`\s+(.+)$", line)
        if not col_match:
            continue

        col_name = col_match.group(1).lower()
        col_spec = col_match.group(2)

        # AUTO_INCREMENT -> SERIAL
        if re.search(r"\bAUTO_INCREMENT\b", col_spec, re.IGNORECASE):
            col_defs.append(f"  {col_name} SERIAL")
            continue

        # enum(...) -> varchar(32) ... CHECK (col_name IN (...))
        enum_match = re.search(r"\benum\s*\(([^)]+)\)", col_spec, re.IGNORECASE)
        if enum_match:
            enum_values = enum_match.group(1)
            col_spec = re.sub(
                r"\benum\s*\([^)]+\)", "VARCHAR(32)", col_spec, flags=re.IGNORECASE
            )
            col_spec = f"{col_spec} CHECK ({col_name} IN ({enum_values}))"

        # char(N) -> varchar(N) to avoid PostgreSQL right-padding with spaces
        col_spec = re.sub(
            r"\bchar\s*\((\d+)\)", r"VARCHAR(\1)", col_spec, flags=re.IGNORECASE
        )

        # Normalize int / smallint / decimal casing
        col_spec = re.sub(r"\bint\b", "INTEGER", col_spec, flags=re.IGNORECASE)
        col_spec = re.sub(r"\bsmallint\b", "SMALLINT", col_spec, flags=re.IGNORECASE)
        col_spec = re.sub(
            r"\bdecimal\s*\(", "NUMERIC(", col_spec, flags=re.IGNORECASE
        )

        # Remove quotes around numeric defaults: DEFAULT '0' -> DEFAULT 0
        col_spec = re.sub(
            r"DEFAULT\s+'(-?\d+(?:\.\d+)?)'", r"DEFAULT \1", col_spec, flags=re.IGNORECASE
        )

        col_defs.append(f"  {col_name} {col_spec}")

    ddl = f"CREATE TABLE {table_name} (\n" + ",\n".join(col_defs) + "\n);"
    return ddl, indexes, fk_alters


def port_mysql_world_to_postgres(mysql_sql: str) -> str:
    """Convert MySQL world.sql content into PostgreSQL-compatible SQL."""
    tables_ddl: dict[str, str] = {}
    tables_inserts: dict[str, list[str]] = {}
    all_indexes: list[str] = []
    all_fks: list[str] = []

    lines = mysql_sql.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()

        # Parse CREATE TABLE block
        create_match = re.match(r"^CREATE\s+TABLE\s+`([^`]+)`\s*\($", line, re.IGNORECASE)
        if create_match:
            table_name = create_match.group(1).lower()
            body: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith(")"):
                body.append(lines[i])
                i += 1
            ddl, idxs, fks = convert_create_table(table_name, body)
            tables_ddl[table_name] = ddl
            tables_inserts.setdefault(table_name, [])
            all_indexes.extend(idxs)
            all_fks.extend(fks)
            i += 1
            continue

        # Parse INSERT INTO statements
        insert_match = re.match(
            r"^INSERT\s+INTO\s+`([^`]+)`\s+VALUES\s+(.+);$", line, re.IGNORECASE
        )
        if insert_match:
            table_name = insert_match.group(1).lower()
            values_clause = unescape_mysql_string_literals(insert_match.group(2))
            tables_inserts.setdefault(table_name, []).append(
                f"INSERT INTO {table_name} VALUES {values_clause};"
            )
            i += 1
            continue

        i += 1

    # Order tables so parent table `country` is created and populated before children
    preferred_order = ["country", "city", "countrylanguage"]
    ordered_tables = [t for t in preferred_order if t in tables_ddl] + [
        t for t in tables_ddl if t not in preferred_order
    ]

    out: list[str] = [
        "-- PostgreSQL port of the official MySQL `world` sample database",
        "-- Generated by world-db-port.py",
        "-- Source: https://dev.mysql.com/doc/world-setup/en/world-setup-installation.html",
        "",
        "BEGIN;",
        "",
    ]

    for tbl in reversed(ordered_tables):
        out.append(f"DROP TABLE IF EXISTS {tbl} CASCADE;")
    out.append("")

    for tbl in ordered_tables:
        out.append(f"-- Table: {tbl}")
        out.append(tables_ddl[tbl])
        out.append("")

    for tbl in ordered_tables:
        inserts = tables_inserts.get(tbl, [])
        out.append(f"-- Data for table: {tbl} ({len(inserts)} rows)")
        out.extend(inserts)
        out.append("")

    if all_indexes:
        out.append("-- Indexes")
        out.extend(all_indexes)
        out.append("")

    if all_fks:
        out.append("-- Foreign key constraints")
        out.extend(all_fks)
        out.append("")

    if "city" in tables_ddl:
        out.append("-- Sync serial sequence for city.id")
        out.append(
            "SELECT setval(pg_get_serial_sequence('city', 'id'), "
            "COALESCE((SELECT MAX(id) FROM city), 1));"
        )
        out.append("")

    out.append("COMMIT;")
    out.append("")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Convert the official MySQL world.sql sample database to PostgreSQL."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Path to local MySQL world.sql file. If omitted, downloads from dev.mysql.com.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("world.sql"),
        help="Output PostgreSQL SQL file path (default: world.sql).",
    )
    args = parser.parse_args()

    if args.input is not None:
        mysql_sql = args.input.read_text(encoding="utf-8")
    else:
        mysql_sql = download_mysql_world_sql()

    pg_sql = port_mysql_world_to_postgres(mysql_sql)
    args.output.write_text(pg_sql, encoding="utf-8")
    print(f"Wrote PostgreSQL world database to {args.output} ({len(pg_sql):,} bytes)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
