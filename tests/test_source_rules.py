"""Static source checks enforcing clock and SQLite money-column rules.

Replaces the nonexistent ``closegate-lint`` referenced in early docs (issue #11).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGES_DIR = REPO_ROOT / "packages"

# Files permitted to read wall-clock time directly (repo-relative POSIX paths).
CLOCK_ALLOWLIST: dict[str, str] = {
    "packages/closegate_policy/src/closegate_policy/clock.py": (
        "Single source of UTC time for closegate (gate_now_utc)."
    ),
    "packages/closegate_agent/src/closegate_agent/auth/routes.py": (
        "OIDC state cookies use itsdangerous.URLSafeTimedSerializer and session cookies "
        "use epoch expiry timestamps that must match real wall-clock time, not fake_now()."
    ),
}

FORBIDDEN_MONEY_SUBSTRINGS = ("amount", "price", "rate", "usd")
_SQL_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_SQL_LINE_COMMENT = re.compile(r"--[^\n]*")
_SQL_REAL_COLUMN = re.compile(
    r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+REAL\b", re.IGNORECASE | re.MULTILINE
)


def find_clock_violations(source: str, filename: str = "<string>") -> list[tuple[int, str]]:
    """Return ``(line, call_name)`` for forbidden wall-clock calls in Python source.

    Catches ``datetime.now()``, ``datetime.utcnow()``, ``time.time()``,
    ``dt.datetime.now()``, and direct imports such as ``from time import time``.
    """
    tree = ast.parse(source, filename=filename)
    direct_time_aliases: set[str] = set()
    time_module_aliases: set[str] = set()
    datetime_module_aliases: set[str] = set()
    datetime_cls_aliases: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name == "time":
                    time_module_aliases.add(bound)
                elif alias.name == "datetime":
                    datetime_module_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "time":
                for alias in node.names:
                    if alias.name == "time":
                        direct_time_aliases.add(alias.asname or alias.name)
            elif node.module == "datetime":
                for alias in node.names:
                    if alias.name == "datetime":
                        datetime_cls_aliases.add(alias.asname or alias.name)

    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in direct_time_aliases:
            violations.append((node.lineno, f"{func.id}()"))
        elif isinstance(func, ast.Attribute):
            attr = func.attr
            value = func.value
            if attr in {"now", "utcnow"}:
                if isinstance(value, ast.Name) and (
                    value.id in datetime_cls_aliases or value.id == "datetime"
                ):
                    violations.append((node.lineno, f"{value.id}.{attr}()"))
                elif (
                    isinstance(value, ast.Attribute)
                    and value.attr == "datetime"
                    and isinstance(value.value, ast.Name)
                    and value.value.id in datetime_module_aliases
                ):
                    violations.append((node.lineno, f"{value.value.id}.datetime.{attr}()"))
            elif attr == "time":
                if isinstance(value, ast.Name) and (
                    value.id in time_module_aliases or value.id == "time"
                ):
                    violations.append((node.lineno, f"{value.id}.time()"))

    return sorted(violations)


def find_real_money_columns(sql: str) -> list[tuple[int, str]]:
    """Return ``(line, column_name)`` for SQLite ``REAL`` columns that look like money."""
    # Preserve line numbers by replacing comment chars (except newlines) with spaces.
    cleaned = _SQL_BLOCK_COMMENT.sub(
        lambda m: re.sub(r"[^\n]", " ", m.group(0)),
        sql,
    )
    cleaned = _SQL_LINE_COMMENT.sub(lambda m: " " * len(m.group(0)), cleaned)
    violations: list[tuple[int, str]] = []
    for match in _SQL_REAL_COLUMN.finditer(cleaned):
        col = match.group(1)
        lower = col.lower()
        if any(sub in lower for sub in FORBIDDEN_MONEY_SUBSTRINGS):
            lineno = cleaned.count("\n", 0, match.start()) + 1
            violations.append((lineno, col))
    return violations


def _iter_src_python_files() -> list[Path]:
    return sorted(PACKAGES_DIR.glob("*/src/**/*.py"))


def _iter_schema_sql_files() -> list[Path]:
    return sorted(PACKAGES_DIR.glob("*/src/**/store/schema.sql"))


def test_no_forbidden_clock_calls() -> None:
    files = _iter_src_python_files()
    assert files, "expected Python source files under packages/*/src/"

    found: list[str] = []
    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in CLOCK_ALLOWLIST:
            continue
        source = path.read_text(encoding="utf-8")
        for lineno, call in find_clock_violations(source, filename=rel):
            found.append(f"{rel}:{lineno}: {call}")

    assert not found, (
        "Direct wall-clock calls found outside closegate_policy.clock "
        "(use gate_now_utc() or document an explicit entry in CLOCK_ALLOWLIST):\n"
        + "\n".join(found)
    )


def test_no_real_money_columns_in_schema() -> None:
    schemas = _iter_schema_sql_files()
    assert schemas, "expected schema.sql files under packages/*/src/**/store/"

    found: list[str] = []
    for path in schemas:
        rel = path.relative_to(REPO_ROOT).as_posix()
        sql = path.read_text(encoding="utf-8")
        for lineno, col in find_real_money_columns(sql):
            found.append(f"{rel}:{lineno}: column {col} uses REAL")

    assert not found, (
        "SQLite REAL column used for a money/price/rate/usd column (use TEXT for Decimal):\n"
        + "\n".join(found)
    )


def test_clock_allowlist_entries_exist() -> None:
    for rel in CLOCK_ALLOWLIST:
        assert (REPO_ROOT / rel).is_file(), f"stale CLOCK_ALLOWLIST entry: {rel}"


def test_source_rule_detectors_catch_violations() -> None:
    sample_py = "\n".join(
        [
            "import datetime as dt",
            "from datetime import datetime, UTC",
            "from time import time as now_ts",
            "import time",
            "a = datetime.now(UTC)",
            "b = datetime.utcnow()",
            "c = dt.datetime.now(UTC)",
            "d = time.time()",
            "e = now_ts()",
        ]
    )
    hits = find_clock_violations(sample_py)
    assert [line for line, _ in hits] == [5, 6, 7, 8, 9]

    sample_sql = "\n".join(
        [
            "CREATE TABLE t (",
            "  -- price_usd REAL (comment only, must be ignored)",
            "  latency_ms REAL NOT NULL,",
            "  net_amount REAL NOT NULL,",
            "  fx_rate real",
            ");",
        ]
    )
    sql_hits = find_real_money_columns(sample_sql)
    assert sql_hits == [(4, "net_amount"), (5, "fx_rate")]
