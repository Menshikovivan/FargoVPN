"""Installer-only PostgreSQL public-schema snapshot and transactional rollback.

Uses the installed application's credentials; never changes roles or other schemas.
All files containing credentials/data are private. No installer/systemd side effects.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from pg_cli import run_pg_cli


def configured_dsn_from_text(text: str) -> str:
    """Resolve the same target as db.database_url without executing config.py."""
    override = os.getenv("FARGOVPN_DATABASE_URL") or os.getenv("DATABASE_URL")
    if override:
        if not override.strip():
            raise ValueError("Empty PostgreSQL environment override")
        return override.strip()
    try:
        tree = ast.parse(text)
    except (SyntaxError, UnicodeError) as error:
        raise ValueError(f"Invalid config.py at line {getattr(error, 'lineno', '?')}") from None
    # Last assignment wins. An unsupported mutation after it must stop the
    # update rather than selecting an earlier database or skipping its backup.
    for node in reversed(tree.body):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(target, ast.Name) and target.id == "DATABASE_URL" for target in targets):
            if node.value is None:  # annotation without a value
                continue
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, (str, type(None))):
                return (node.value.value or "").strip()
            raise ValueError(f"Dynamic DATABASE_URL at line {node.lineno}, cannot verify the rollback target")
        for item in ast.walk(node):
            if ((isinstance(item, ast.Name) and item.id == "DATABASE_URL" and not isinstance(item.ctx, ast.Load))
                    or (isinstance(item, ast.alias) and (item.asname or item.name) in {"DATABASE_URL", "*"})
                    or (isinstance(item, ast.Subscript) and not isinstance(item.ctx, ast.Load)
                        and isinstance(item.slice, ast.Constant) and item.slice.value == "DATABASE_URL")
                    or (isinstance(item, ast.keyword) and item.arg == "DATABASE_URL")
                    or (isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id == "exec")):
                raise ValueError(f"Ambiguous DATABASE_URL at line {node.lineno}, cannot verify the rollback target")
    return ""


def configured_dsn(app: Path) -> str:
    config = app / "config.py"
    try:
        text = config.read_text(encoding="utf-8") if config.exists() else ""
    except UnicodeError:
        raise ValueError("Invalid config.py encoding") from None
    return configured_dsn_from_text(text)


def private_write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(text)


def require_private(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Rollback inputs must be regular private files")
    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ValueError("Rollback inputs require current-user ownership and mode 0600")


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def snapshot(app: Path, prefix: Path) -> None:
    dsn = configured_dsn(app)
    metadata = prefix.with_suffix(".json")
    if not dsn:
        private_write(metadata, json.dumps({"postgresql": False}))
        return
    dump = prefix.with_suffix(".sql")
    part = dump.with_suffix(".sql.part")
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            run_pg_cli(dsn, "pg_dump", "--schema=public", "--format=plain", "--no-owner",
                       stdout=output, timeout=600)
        if part.stat().st_size < 100:
            raise RuntimeError("PostgreSQL rollback dump is incomplete")
        part.replace(dump)
        private_write(metadata, json.dumps({"postgresql": True, "dsn": dsn, "sha256": digest(dump)}))
    finally:
        part.unlink(missing_ok=True)


def restore(prefix: Path) -> None:
    metadata_path = prefix.with_suffix(".json")
    require_private(metadata_path)
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if not metadata["postgresql"]:
        return
    # The metadata cannot redirect the privileged restore to another file.
    dump = prefix.with_suffix(".sql")
    require_private(dump)
    if digest(dump) != metadata.get("sha256"):
        raise ValueError("PostgreSQL rollback snapshot checksum mismatch")
    # Execute the reset and the complete dump in ONE transaction: a failed
    # restore rolls back the reset as well, rather than leaving an empty DB.
    fd, filename = tempfile.mkstemp(prefix=".rollback-", suffix=".sql", dir=dump.parent)
    try:
        with os.fdopen(fd, "wb") as output, dump.open("rb") as original:
            output.write(b"DROP SCHEMA IF EXISTS public CASCADE;\n")
            import shutil
            shutil.copyfileobj(original, output)
        run_pg_cli(metadata["dsn"], "psql", "--single-transaction", "--set", "ON_ERROR_STOP=1",
                   "--file", filename, timeout=600)
    finally:
        Path(filename).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("snapshot", "restore"))
    parser.add_argument("prefix", type=Path)
    parser.add_argument("--app", type=Path)
    args = parser.parse_args()
    if args.action == "snapshot":
        if args.app is None:
            parser.error("snapshot requires --app")
        snapshot(args.app, args.prefix)
    else:
        restore(args.prefix)


if __name__ == "__main__":
    main()
