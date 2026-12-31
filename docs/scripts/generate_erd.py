"""Render the ERD from an already migrated PostgreSQL database.

Set BURSAR_ERD_DATABASE_URL to a disposable database migrated with bursar migrate.
The database is read only; application tables and rows are never changed.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import psycopg2

OUTPUT = Path(__file__).resolve().parents[1] / "docs/concepts/database-schema.md"


def render(dsn: str) -> str:
    with (
        psycopg2.connect(dsn, options="-c default_transaction_read_only=on") as conn,
        conn.cursor() as cur,
    ):
        cur.execute("""
            SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
                   EXISTS (SELECT 1 FROM pg_constraint p
                           WHERE p.conrelid=c.oid AND p.contype='p' AND a.attnum=ANY(p.conkey)),
                   EXISTS (SELECT 1 FROM pg_constraint f
                           WHERE f.conrelid=c.oid AND f.contype='f' AND a.attnum=ANY(f.conkey))
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=c.oid
            WHERE n.nspname='bursar' AND c.relkind IN ('r','p') AND NOT c.relispartition
              AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY c.relname,a.attnum
        """)
        columns = cur.fetchall()
        cur.execute("""
            SELECT child.relname, parent.relname, fk.conname,
                   ARRAY(SELECT a.attname FROM unnest(fk.conkey) WITH ORDINALITY k(attnum,ord)
                         JOIN pg_attribute a ON a.attrelid=child.oid AND a.attnum=k.attnum ORDER BY k.ord),
                   ARRAY(SELECT a.attname FROM unnest(fk.confkey) WITH ORDINALITY k(attnum,ord)
                         JOIN pg_attribute a ON a.attrelid=parent.oid AND a.attnum=k.attnum ORDER BY k.ord),
                   EXISTS (SELECT 1 FROM unnest(fk.conkey) k(attnum)
                               JOIN pg_attribute a ON a.attrelid=child.oid AND a.attnum=k.attnum
                               WHERE NOT a.attnotnull),
                   EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid=child.oid AND i.indisunique
                           AND i.indisvalid AND i.indexprs IS NULL
                           -- Only non-null references form an edge. A unique index
                           -- excluding null FK values still covers every such edge.
                           AND (i.indpred IS NULL OR EXISTS (
                               SELECT 1 FROM pg_attribute a
                               WHERE a.attrelid = child.oid AND a.attnum = ANY(fk.conkey)
                                 AND pg_get_expr(i.indpred, i.indrelid) = format('(%I IS NOT NULL)', a.attname)
                           ))
                           AND NOT EXISTS (
                               SELECT 1 FROM unnest(i.indkey::smallint[]) WITH ORDINALITY k(attnum, ord)
                               WHERE k.ord <= i.indnkeyatts AND NOT (k.attnum = ANY(fk.conkey))
                           ))
            FROM pg_constraint fk JOIN pg_class child ON child.oid=fk.conrelid
            JOIN pg_class parent ON parent.oid=fk.confrelid
            JOIN pg_namespace n ON n.oid=child.relnamespace
            WHERE n.nspname='bursar' AND fk.contype='f' AND fk.conparentid=0
              AND NOT child.relispartition AND NOT parent.relispartition
            ORDER BY child.relname, fk.conname
        """)
        relationships = cur.fetchall()
    lines = ["erDiagram"]
    previous = None
    for table, name, typ, pk, fk in columns:
        if table != previous:
            if previous is not None:
                lines.append("    }")
            lines.append(f"    {table} {{")
            previous = table
        # Mermaid identifiers cannot contain spaces, punctuation, or brackets.
        safe_type = re.sub(r"[^a-zA-Z0-9_]", "_", typ).strip("_") or "value"
        keys = ",".join(key for enabled, key in ((pk, "PK"), (fk, "FK")) if enabled)
        lines.append(f"        {safe_type} {name}" + (f" {keys}" if keys else ""))
    if previous is not None:
        lines.append("    }")
    for (
        child,
        parent,
        _name,
        child_cols,
        parent_cols,
        optional,
        unique,
    ) in relationships:
        parent_end = "|o" if optional else "||"
        child_end = "o|" if unique else "o{"
        label = ", ".join(child_cols) + " to " + ", ".join(parent_cols)
        lines.append(f'    {parent} {parent_end}--{child_end} {child} : "{label}"')
    return "\n".join(lines)


GROUPS = (
    (
        "Tenant and operations",
        {
            "tenants",
            "subjects",
            "schema_migrations",
            "storage_settings",
            "event_outbox",
        },
    ),
    ("Catalog", set()),
    (
        "Accounts and ledger",
        {
            "credit_accounts",
            "credit_ledger_entries",
            "credit_lots",
            "credit_lot_sources",
            "credit_lot_allocations",
            "credit_lot_source_allocations",
            "credit_lot_restorations",
            "credit_lot_source_restorations",
        },
    ),
    (
        "Usage and leases",
        {
            "cancelled_charge_keys",
            "credit_usage_charges",
            "credit_leases",
            "credit_lease_quota_reservations",
            "usage_charge_payloads",
            "usage_charge_reversals",
            "usage_daily_rollups",
            "usage_rollup_contributions",
            "usage_backend_cutover_items",
        },
    ),
    (
        "Plans, quotas, and grants",
        {
            "account_plan_assignments",
            "account_plan_assignment_history",
            "plan_assignment_changes",
            "allowance_windows",
            "quota_windows",
            "quota_events",
            "quota_usage_events",
            "grant_program_events",
            "grant_award_executions",
            "credit_plan_migrations",
        },
    ),
    ("Teams", {"credit_teams", "credit_team_members", "credit_team_usage_charges"}),
    ("Billing", set()),
)


def render_index(dsn: str) -> str:
    """Describe all parent tables and their direct foreign-key targets."""
    with (
        psycopg2.connect(dsn, options="-c default_transaction_read_only=on") as conn,
        conn.cursor() as cur,
    ):
        cur.execute("""
            SELECT c.relname, obj_description(c.oid, 'pg_class')
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'bursar' AND c.relkind IN ('r', 'p')
              AND NOT c.relispartition
            ORDER BY c.relname
        """)
        tables = cur.fetchall()
        cur.execute("""
            SELECT DISTINCT child.relname, parent.relname
            FROM pg_constraint fk
            JOIN pg_class child ON child.oid = fk.conrelid
            JOIN pg_class parent ON parent.oid = fk.confrelid
            JOIN pg_namespace n ON n.oid = child.relnamespace
            WHERE n.nspname = 'bursar' AND fk.contype = 'f' AND fk.conparentid = 0
              AND NOT child.relispartition AND NOT parent.relispartition
            ORDER BY child.relname, parent.relname
        """)
        parents = {}
        for child, parent in cur.fetchall():
            parents.setdefault(child, []).append(parent)

    grouped = {name: [] for name, _ in GROUPS}
    for table, comment in tables:
        matches = [name for name, members in GROUPS if table in members]
        if table.startswith("catalog_"):
            matches.append("Catalog")
        if table.startswith("billing_"):
            matches.append("Billing")
        if len(matches) != 1:
            raise ValueError(
                f"Assign table {table} to exactly one schema group: {matches}"
            )
        grouped[matches[0]].append((table, comment))

    lines = []
    for group, _ in GROUPS:
        lines.append(f"## {group}\n")
        for table, comment in grouped[group]:
            description = " ".join((comment or "Schema metadata.").split())
            anchor = table.replace("_", "-")
            lines.append(f"### `{table}` {{/* #table-{anchor} */}}\n")
            lines.append(description)
            targets = [p for p in parents.get(table, []) if p != table]
            if targets:
                links = ", ".join(
                    f"[`{p}`](#table-{p.replace('_', '-')})" for p in targets
                )
                lines.append(f"\nReferences {links}.")
            lines.append("")
    return "\n".join(lines)


def main() -> None:
    dsn = os.environ.get("BURSAR_ERD_DATABASE_URL")
    if not dsn:
        sys.exit(
            "Set BURSAR_ERD_DATABASE_URL to a migrated, disposable Bursar database"
        )
    diagram = render(dsn)
    index = render_index(dsn)
    OUTPUT.write_text(
        """---
title: Database schema
sidebar_label: Database schema
description: Generated ERD for Bursar's PostgreSQL schema.
toc_max_heading_level: 2
mdx:
  format: mdx
---

{/* Generated from PostgreSQL by docs/scripts/generate_erd.py; do not edit manually. */}

import SchemaErd from "@site/src/components/SchemaErd";

# Database schema

This reference groups the migrated parent tables by function. Each entry uses the database table comment and links to its direct foreign-key targets. Partitioned tables appear once under the parent name. Use the complete diagram for columns, key order, optionality, and uniqueness.

When joining tenant data, match `tenant_id` along with the record ID. For example, `credit_lots(tenant_id, account_id)` references `credit_accounts(tenant_id, id)`.

The catalog revision's `source_document` holds the full pricing configuration. For credit audits, subtract lot allocations from the magnitude of a debit to find the unfunded amount. For a credit, subtract lot contributions and refund restorations to find the amount that repaid debt.

Regenerate this page with `BURSAR_ERD_DATABASE_URL` pointing to a disposable database migrated with `bursar migrate`, then run `bun run generate:erd` in `docs/`.

"""
        + index
        + """
## Complete relationship diagram

Each line represents a foreign key. Labels list child and parent columns in key order. Symbols show optionality and uniqueness.

<details className="schema-erd">
<summary>Show complete ERD</summary>

<SchemaErd>

```mermaid
"""
        + diagram
        + "\n```\n\n</SchemaErd>\n\n</details>\n"
    )
    print(f"Wrote {OUTPUT}")


if __name__ == "__main__":
    main()
