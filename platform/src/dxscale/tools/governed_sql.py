"""A deliberately narrow SQL capability; policy never comes from the model.

Use a dedicated Postgres role granted SELECT only on tenant-scoped views. The
structured request cannot supply SQL expressions, functions, joins, or writes.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


def identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", value):
        raise ValueError("Invalid SQL identifier")
    return '"' + value + '"'


@dataclass(frozen=True)
class SQLPolicy:
    dsn: str
    tables: dict[str, list[str]]
    max_rows: int = 100
    max_bytes: int = 32768

    def __post_init__(self):
        if not isinstance(self.tables, dict) or not self.tables:
            raise ValueError("At least one authorized view is required")
        if not 1 <= self.max_rows <= 100 or not 1 <= self.max_bytes <= 32768:
            raise ValueError("Policy limits exceed platform maximum")
        for table, columns in self.tables.items():
            if not isinstance(table, str) or len(table.split(".")) != 2:
                raise ValueError("Policy requires schema-qualified tables")
            for part in table.split("."):
                identifier(part)
            if not isinstance(columns, list) or not columns:
                raise ValueError("Policy requires explicit columns")
            for column in columns:
                identifier(column)

    def compile(self, args: dict[str, Any]) -> tuple[str, list[Any]]:
        if set(args) - {"table", "columns", "equals", "limit"}:
            raise ValueError("Unknown query parameter")
        table = args.get("table")
        if not isinstance(table, str) or table not in self.tables:
            raise ValueError("Table not authorized")
        parts = table.split(".")
        if len(parts) != 2:
            raise ValueError("Policy requires schema-qualified tables")
        columns = args.get("columns")
        allowed = self.tables[table]
        if not isinstance(columns, list) or not columns or len(columns) > 32:
            raise ValueError("Select between one and 32 columns")
        if any(not isinstance(c, str) or c not in allowed for c in columns):
            raise ValueError("Column not authorized")
        limit = args.get("limit", self.max_rows)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= self.max_rows:
            raise ValueError("Invalid row limit")
        equals = args.get("equals", {})
        if not isinstance(equals, dict) or len(equals) > 16:
            raise ValueError("Invalid equality filters")
        values: list[Any] = []
        clauses = []
        for key, value in equals.items():
            if key not in allowed or not isinstance(value, (str, int, float, bool, type(None))):
                raise ValueError("Filter not authorized")
            if isinstance(value, str) and len(value) > 4096:
                raise ValueError("Filter too large")
            values.append(value)
            clauses.append(f"{identifier(key)} IS NOT DISTINCT FROM ${len(values)}")
        values.append(limit)
        sql = "SELECT " + ", ".join(identifier(c) for c in columns)
        sql += " FROM " + ".".join(identifier(p) for p in parts)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        return sql + f" LIMIT ${len(values)}", values


async def query_readonly(policy: SQLPolicy, args: dict[str, Any], connect: Callable | None = None):
    sql, values = policy.compile(args)
    if connect is None:
        import asyncpg
        connect = asyncpg.connect
    conn = await connect(policy.dsn, timeout=5, command_timeout=10)
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            await conn.execute("SET LOCAL lock_timeout = '2s'")
            rows = await conn.fetch(sql, *values)
        result = {"rows": [dict(row) for row in rows], "row_count": len(rows)}
        encoded = json.dumps(result, default=str, allow_nan=False)
        if len(encoded.encode()) > policy.max_bytes:
            raise ValueError("Query output exceeds limit; select fewer rows/columns")
        return encoded
    finally:
        await conn.close()
