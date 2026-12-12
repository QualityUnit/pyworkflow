#!/usr/bin/env python3
"""Fail CI when a database schema change does not ship as a new migration.

Workers trust ``schema_versions`` alone to decide whether any DDL is needed
(issue #813): when the database is at the latest migration they run no DDL at
all. A schema change that is not a new migration therefore never reaches an
existing database. Two rules make that impossible to get wrong:

1. **Placement.** Schema DDL lives only in ``*MigrationRunner`` classes
   (or a ``Migration(up_sql=...)`` definition).
   A DDL string (CREATE/ALTER/DROP TABLE/INDEX/..., Citus distribution calls)
   anywhere else in ``pyworkflow/`` fails the check, whatever the diff.
   Strings inside ``raise`` statements and docstrings are ignored.
   ``UNMANAGED_FILES`` lists the backends that have no migration framework yet.

2. **Immutability.** Each migration's code is keyed by its version:
   its ``Migration(...)`` definition, its ``if migration.version == N`` branch
   in a runner's ``apply_migration``, and runner methods named ``_v<N>_*``.
   Compared with the base revision:

   - a migration that exists at the base was edited or removed -> fail;
   - other runner code that contains DDL (e.g. ``ensure_schema_versions_table``)
     changed while the latest migration version did not increase -> fail;
   - versioned code for a version that has no ``Migration`` registered -> fail
     (it would never run).

Code is compared as normalized ASTs (``ast.unparse``) with docstrings and
``logger.*`` calls removed, so comments, formatting and log text do not count.

Stdlib only; reads the base revision with ``git show``.

Usage:
    python scripts/check_schema_migrations.py --base origin/main
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

PACKAGE = "pyworkflow"
MIGRATIONS_FILE = "pyworkflow/storage/migrations/base.py"
RUNNER_SUFFIX = "MigrationRunner"

# Backends that issue DDL outside a migration framework. Each entry is a known
# gap, not a precedent: new backends must use a MigrationRunner.
UNMANAGED_FILES: dict[str, str] = {
    "pyworkflow/storage/cassandra.py": "Cassandra backend has no migration framework yet",
}

DDL_PATTERN = re.compile(
    r"\b(?:CREATE|ALTER|DROP|TRUNCATE)\s+(?:UNIQUE\s+)?"
    r"(?:TABLE|INDEX|TYPE|SCHEMA|EXTENSION|KEYSPACE|VIEW|MATERIALIZED\s+VIEW|SEQUENCE)\b"
    r"|\b(?:create_distributed_table|create_reference_table|undistribute_table"
    r"|alter_distributed_table)\b",
    re.IGNORECASE,
)
VERSIONED_METHOD = re.compile(r"^_v(\d+)_\w+$")

Reader = Callable[[str], "str | None"]
Fingerprints = dict[str, str]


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


def _ddl_strings(node: ast.AST) -> list[tuple[ast.Constant, str]]:
    """(node, matched DDL) for DDL string constants under node.

    Docstrings and strings inside ``raise`` statements (error messages that
    tell an operator what to run) are not DDL the code issues.
    """
    skip: set[int] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Raise):
            skip.update(id(n) for n in ast.walk(sub))
        body = getattr(sub, "body", None)
        if (
            isinstance(sub, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and isinstance(body, list)
            and body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
        ):
            skip.add(id(body[0].value))
    found = []
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Constant)
            and isinstance(sub.value, str)
            and id(sub) not in skip
            and (match := DDL_PATTERN.search(sub.value))
        ):
            found.append((sub, match.group(0)))
    return found


def _runner_classes(tree: ast.Module) -> Iterable[ast.ClassDef]:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.endswith(RUNNER_SUFFIX):
            yield node


def _migration_calls(tree: ast.AST) -> Iterable[ast.Call]:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Migration"
        ):
            yield node


def find_misplaced_ddl(path: str, src: str) -> list[str]:
    """Rule 1: DDL strings in ``src`` that are outside every *MigrationRunner class."""
    if path in UNMANAGED_FILES:
        return []
    tree = ast.parse(src)
    inside = {id(n) for cls in _runner_classes(tree) for n in ast.walk(cls)}
    inside.update(id(n) for call in _migration_calls(tree) for n in ast.walk(call))
    errors = []
    for node, ddl in _ddl_strings(tree):
        if id(node) not in inside:
            errors.append(
                f"{path}:{node.lineno}: schema DDL ({ddl!r}) outside a *{RUNNER_SUFFIX} class. "
                "Schema DDL lives only in migrations."
            )
    return errors


def _version_branches(func: ast.AST) -> dict[int, str]:
    """The normalized body of each ``if <x>.version == N`` branch."""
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
    return branches


def collect(read: Reader, paths: Iterable[str]) -> tuple[int, Fingerprints]:
    """Return (latest migration version, {key: normalized code}) for one revision.

    Keys ending in ``[vN]`` belong to migration N; other keys are runner
    methods that contain DDL but no version.
    """
    fingerprints: Fingerprints = {}
    latest = 0

    src = read(MIGRATIONS_FILE)
    if src is not None:
        for node in _migration_calls(ast.parse(src)):
            kw = {k.arg: k.value for k in node.keywords}
            version = kw.get("version")
            if isinstance(version, ast.Constant) and isinstance(version.value, int):
                latest = max(latest, version.value)
                fingerprints[f"migration[v{version.value}]"] = _norm(node)

    for path in sorted(set(paths)):
        text = read(path)
        if text is None:
            continue
        for cls in _runner_classes(ast.parse(text)):
            for item in cls.body:
                if not isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                key = f"{path}:{cls.name}.{item.name}"
                versioned = VERSIONED_METHOD.match(item.name)
                if versioned:
                    fingerprints[f"{key}[v{int(versioned.group(1))}]"] = _norm(item)
                    continue
                if item.name == "apply_migration":
                    for branch_version, code in _version_branches(item).items():
                        fingerprints[f"{key}[v{branch_version}]"] = code
                    continue
                if _ddl_strings(item):
                    fingerprints[key] = _norm(item)
    return latest, fingerprints


def _key_version(key: str) -> int | None:
    match = re.search(r"\[v(\d+)\]$", key)
    return int(match.group(1)) if match else None


def check(base: tuple[int, Fingerprints], head: tuple[int, Fingerprints]) -> list[str]:
    """Rule 2: return the violations between two revisions (empty when fine)."""
    base_latest, base_fp = base
    head_latest, head_fp = head
    errors: list[str] = []

    if head_latest < base_latest:
        errors.append(f"latest migration went backwards: v{base_latest} -> v{head_latest}")

    for key in sorted(head_fp):
        version = _key_version(key)
        if version is not None and version > head_latest:
            errors.append(
                f"{key}: code for migration v{version}, but no Migration(version={version}) "
                f"is registered in {MIGRATIONS_FILE}, so it would never run."
            )

    changed_unversioned: list[str] = []
    for key in sorted(set(base_fp) | set(head_fp)):
        before, after = base_fp.get(key), head_fp.get(key)
        if before == after:
            continue
        version = _key_version(key)
        if version is not None:
            if before is not None and version <= base_latest:
                what = "removed" if after is None else "edited"
                errors.append(
                    f"{key}: migration v{version} has shipped and was {what}. "
                    "Never change a shipped migration; add a new one instead."
                )
        else:
            changed_unversioned.append(key)

    if changed_unversioned and head_latest <= base_latest:
        errors.append(
            "schema code changed without a new migration "
            f"(latest is still v{head_latest}): {', '.join(changed_unversioned)}. "
            f"Add migration v{base_latest + 1} that applies this change to existing "
            "databases; workers only run DDL when schema_versions is behind."
        )
    return errors


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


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

    merge_base = _git("merge-base", args.base, "HEAD").strip()
    root = Path(_git("rev-parse", "--show-toplevel").strip())

    head_paths = sorted(
        str(p.relative_to(root)) for p in (root / PACKAGE).rglob("*.py") if p.is_file()
    )
    base_paths = [
        p
        for p in _git("ls-tree", "-r", "--name-only", merge_base, PACKAGE).split()
        if p.endswith(".py")
    ]

    head_read = _tree_reader(root)
    errors: list[str] = []
    for path in head_paths:
        src = head_read(path)
        if src is not None:
            errors.extend(find_misplaced_ddl(path, src))

    paths = set(head_paths) | set(base_paths)
    base = collect(_git_reader(merge_base), paths)
    head = collect(head_read, paths)
    errors.extend(check(base, head))
    if errors:
        print("Schema migration check FAILED:")
        for err in errors:
            print(f"  - {err}")
        return 1
    print(f"Schema migration check passed (base v{base[0]} @ {merge_base[:12]}, head v{head[0]}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
