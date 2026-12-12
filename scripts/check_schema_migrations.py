#!/usr/bin/env python3
"""Fail CI when database schema code changes without a new migration.

Rule: every schema change ships as a new, higher-numbered migration, and a
migration that has shipped is never edited. Workers trust ``schema_versions``
alone to decide whether any DDL is needed (issue #813), so a schema change
that does not bump the version never reaches an existing database.

The check compares the schema-defining code of a base revision with the
working tree. Code is compared as normalized ASTs (``ast.unparse``) with
docstrings and ``logger.*`` calls removed, so comments, formatting and log
text do not count as schema changes. It fails when:

1. any schema-defining function changed but the latest migration version
   did not increase;
2. a migration that exists at the base revision was edited or removed
   (its ``Migration(...)`` definition or its ``if migration.version == N``
   branch in a runner's ``apply_migration``).

Stdlib only; reads the base revision with ``git show``.

Usage:
    python scripts/check_schema_migrations.py --base origin/main
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

MIGRATIONS_FILE = "pyworkflow/storage/migrations/base.py"

# (file, class, method) for every function that issues schema DDL.
SCHEMA_FUNCTIONS: list[tuple[str, str, str]] = [
    ("pyworkflow/storage/postgres.py", "PostgresMigrationRunner", "ensure_schema_versions_table"),
    ("pyworkflow/storage/postgres.py", "PostgresMigrationRunner", "apply_migration"),
    ("pyworkflow/storage/postgres.py", "PostgresStorageBackend", "_initialize_schema"),
    ("pyworkflow/storage/citus.py", "CitusMigrationRunner", "apply_migration"),
    ("pyworkflow/storage/citus.py", "CitusStorageBackend", "_initialize_schema"),
    ("pyworkflow/storage/citus.py", "CitusStorageBackend", "_distribute_tables"),
    ("pyworkflow/storage/sqlite.py", "SQLiteMigrationRunner", "ensure_schema_versions_table"),
    ("pyworkflow/storage/sqlite.py", "SQLiteMigrationRunner", "apply_migration"),
    ("pyworkflow/storage/sqlite.py", "SQLiteStorageBackend", "_initialize_schema"),
    ("pyworkflow/storage/mysql.py", "MySQLMigrationRunner", "ensure_schema_versions_table"),
    ("pyworkflow/storage/mysql.py", "MySQLMigrationRunner", "apply_migration"),
    ("pyworkflow/storage/mysql.py", "MySQLStorageBackend", "_initialize_schema"),
]

Reader = Callable[[str], "str | None"]


class _Normalize(ast.NodeTransformer):
    """Drop docstrings and logger calls so only behaviour is compared."""

    def _strip(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out = []
        for i, stmt in enumerate(body):
            if (
                i == 0
                and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue
            if _is_logger_call(stmt):
                continue
            out.append(stmt)
        return out or [ast.Pass()]

    def generic_visit(self, node: ast.AST) -> ast.AST:
        super().generic_visit(node)
        for field in ("body", "orelse", "finalbody"):
            stmts = getattr(node, field, None)
            if isinstance(stmts, list) and stmts and isinstance(stmts[0], ast.stmt):
                setattr(node, field, self._strip(stmts))
        return node


def _is_logger_call(stmt: ast.stmt) -> bool:
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return False
    func = stmt.value.func
    while isinstance(func, ast.Attribute):
        func = func.value
        if isinstance(func, ast.Call):  # logger.opt(...).info(...)
            func = func.func
    return isinstance(func, ast.Name) and func.id == "logger"


def _norm(node: ast.AST) -> str:
    return ast.unparse(_Normalize().visit(node))


def _find_method(tree: ast.Module, cls: str, method: str) -> ast.AST | None:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and item.name == method:
                    return item
    return None


def _version_branches(func: ast.AST) -> tuple[dict[int, str], str]:
    """Split apply_migration into per-version branches and the shared rest."""
    branches: dict[int, str] = {}
    for node in ast.walk(func):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Attribute)
            and test.left.attr == "version"
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Eq)
            and isinstance(test.comparators[0], ast.Constant)
            and isinstance(test.comparators[0].value, int)
        ):
            body = ast.Module(body=node.body, type_ignores=[])
            branches[test.comparators[0].value] = _norm(body)
            node.body = [ast.Pass()]  # leave the shared skeleton without branch bodies
    return branches, _norm(func)


def collect(read: Reader) -> tuple[int, dict[str, str]]:
    """Return (latest migration version, {key: normalized code}) for one revision."""
    fingerprints: dict[str, str] = {}
    latest = 0

    src = read(MIGRATIONS_FILE)
    if src is not None:
        for node in ast.walk(ast.parse(src)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Migration"
            ):
                kw = {k.arg: k.value for k in node.keywords}
                version = kw.get("version")
                if isinstance(version, ast.Constant) and isinstance(version.value, int):
                    latest = max(latest, version.value)
                    fingerprints[f"migration[v{version.value}]"] = _norm(node)

    trees: dict[str, ast.Module | None] = {}
    for path, cls, method in SCHEMA_FUNCTIONS:
        if path not in trees:
            text = read(path)
            trees[path] = ast.parse(text) if text is not None else None
        tree = trees[path]
        func = _find_method(tree, cls, method) if tree is not None else None
        if func is None:
            continue
        key = f"{cls}.{method}"
        if method == "apply_migration":
            branches, rest = _version_branches(func)
            fingerprints[key] = rest
            for branch_version, code in branches.items():
                fingerprints[f"{key}[v{branch_version}]"] = code
        else:
            fingerprints[key] = _norm(func)
    return latest, fingerprints


def _shipped_version(key: str) -> int | None:
    if key.endswith("]") and "[v" in key:
        return int(key[key.rindex("[v") + 2 : -1])
    return None


def check(base: tuple[int, dict[str, str]], head: tuple[int, dict[str, str]]) -> list[str]:
    """Return a list of rule violations (empty when the change is fine)."""
    base_latest, base_fp = base
    head_latest, head_fp = head
    errors: list[str] = []

    if head_latest < base_latest:
        errors.append(f"latest migration went backwards: v{base_latest} -> v{head_latest}")

    changed_schema_code: list[str] = []
    for key in sorted(set(base_fp) | set(head_fp)):
        before, after = base_fp.get(key), head_fp.get(key)
        if before == after or before is None:
            # Unchanged, or new code (e.g. a new backend's runner) - nothing to compare.
            continue
        version = _shipped_version(key)
        if version is not None and version <= base_latest:
            what = "removed" if after is None else "edited"
            errors.append(
                f"{key}: migration v{version} has shipped and was {what}. "
                "Never change a shipped migration; add a new one instead."
            )
        elif version is None:
            changed_schema_code.append(key)

    if changed_schema_code and head_latest <= base_latest:
        errors.append(
            "schema code changed without a new migration "
            f"(latest is still v{head_latest}): {', '.join(changed_schema_code)}. "
            f"Add migration v{base_latest + 1} that applies this change to existing "
            "databases; workers only run DDL when schema_versions is behind."
        )
    return errors


def _git_reader(rev: str) -> Reader:
    def read(path: str) -> str | None:
        result = subprocess.run(
            ["git", "show", f"{rev}:{path}"], capture_output=True, text=True, check=False
        )
        return result.stdout if result.returncode == 0 else None

    return read


def _tree_reader(root: Path) -> Reader:
    def read(path: str) -> str | None:
        file = root / path
        return file.read_text() if file.exists() else None

    return read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", required=True, help="git revision to compare against")
    args = parser.parse_args(argv)

    merge_base = subprocess.run(
        ["git", "merge-base", args.base, "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    root = Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True
        ).stdout.strip()
    )

    base = collect(_git_reader(merge_base))
    head = collect(_tree_reader(root))
    errors = check(base, head)
    if errors:
        print("Schema migration check FAILED:")
        for err in errors:
            print(f"  - {err}")
        return 1
    print(f"Schema migration check passed (base v{base[0]} @ {merge_base[:12]}, head v{head[0]}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
