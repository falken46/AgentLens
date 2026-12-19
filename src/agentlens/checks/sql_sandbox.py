"""Read-only SQL AST audit (sqlglot) and isolated SQLite execution sandbox."""

import sqlite3
from decimal import Decimal, InvalidOperation

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from agentlens.contracts import Contract

_FORBIDDEN_EXPRESSIONS = (
    exp.Alter,
    exp.Attach,
    exp.Command,
    exp.Commit,
    exp.Create,
    exp.Delete,
    exp.Detach,
    exp.Drop,
    exp.Insert,
    exp.Merge,
    exp.Pragma,
    exp.Rollback,
    exp.Transaction,
    exp.Update,
)
_BLOCKED_FUNCTIONS = frozenset({"load_extension"})


class UnsafeSqlError(ValueError):
    """Raised when an agent-generated SQL statement fails read-only AST auditing."""


class SqlAudit(Contract):
    safe: bool
    reason: str | None = None
    tables: tuple[str, ...] = ()
    joins: tuple[str, ...] = ()
    has_count_star: bool = False
    has_count_distinct: bool = False


def audit_sql(sql: str) -> SqlAudit:
    """Statically verify SQL is a single read-only SELECT and extract diagnostic structure."""
    if not sql.strip():
        return SqlAudit(safe=False, reason="empty_sql")
    try:
        statements = [stmt for stmt in sqlglot.parse(sql, read="sqlite") if stmt is not None]
    except SqlglotError:
        return SqlAudit(safe=False, reason="parse_error")

    if len(statements) != 1:
        return SqlAudit(safe=False, reason="multi_statement_disallowed")

    root = statements[0]
    if not isinstance(root, exp.Select):
        return SqlAudit(safe=False, reason=f"disallowed_root:{root.key}")

    for node in root.walk():
        if isinstance(node, _FORBIDDEN_EXPRESSIONS):
            return SqlAudit(safe=False, reason=f"forbidden_node:{node.key}")
        if isinstance(node, exp.Anonymous) and node.name.lower() in _BLOCKED_FUNCTIONS:
            return SqlAudit(safe=False, reason=f"forbidden_function:{node.name.lower()}")
        if isinstance(node, exp.Func) and node.key.lower() in _BLOCKED_FUNCTIONS:
            return SqlAudit(safe=False, reason=f"forbidden_function:{node.key.lower()}")

    tables = tuple(sorted({t.name.lower() for t in root.find_all(exp.Table) if t.name}))
    joins = tuple((j.side or "INNER").upper() for j in root.find_all(exp.Join))
    has_count_star = any(isinstance(c.this, exp.Star) for c in root.find_all(exp.Count))
    has_count_distinct = any(isinstance(c.this, exp.Distinct) for c in root.find_all(exp.Count))
    return SqlAudit(
        safe=True,
        tables=tables,
        joins=joins,
        has_count_star=has_count_star,
        has_count_distinct=has_count_distinct,
    )


def clone_to_memory(src: sqlite3.Connection) -> sqlite3.Connection:
    """Clone any SQLite connection into an isolated in-memory database."""
    mem = sqlite3.connect(":memory:")
    src.backup(mem)
    return mem


def _readonly_authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    dbname: str | None,
    source: str | None,
) -> int:
    del arg2, dbname, source
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        if arg1 and arg1.lower() in _BLOCKED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _to_decimal(raw: object) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("Expected numeric SQL result")
    if not isinstance(raw, (int, float, Decimal, str)):
        raise ValueError(f"Unsupported SQL scalar type: {type(raw).__name__}")
    try:
        value = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError("Invalid numeric SQL result") from exc
    if not value.is_finite():
        raise ValueError("Non-finite SQL result")
    return value


def execute_week_metric(conn: sqlite3.Connection, sql: str, target_week: int) -> Decimal:
    """Execute audited read-only SQL in an isolated memory clone and extract a target-week value.

    Accepts either:
    - a single scalar row/column query (e.g. WHERE iso_week = 13), or
    - a grouped 2-column query returning (iso_week, metric_value) rows.
    """
    audit = audit_sql(sql)
    if not audit.safe:
        raise UnsafeSqlError(audit.reason or "unsafe_sql")

    sandbox = clone_to_memory(conn)
    try:
        sandbox.set_authorizer(_readonly_authorizer)
        rows = sandbox.execute(sql).fetchall()
    finally:
        sandbox.close()

    if not rows:
        return Decimal("0")
    width = len(rows[0])
    if width == 1 and len(rows) == 1:
        return _to_decimal(rows[0][0])
    if width == 2:
        by_week = {int(row[0]): _to_decimal(row[1]) for row in rows}
        return by_week.get(target_week, Decimal("0"))
    raise ValueError(f"Expected 1 scalar cell or (iso_week, value) rows, got {len(rows)}x{width}")
