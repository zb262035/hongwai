"""Snapshot-first migration. Stop target services before migration or rollback.

Prefer --source-dir with an externally captured consistent SQLite backup/offline
snapshot. A live directory copy is not a consistent database snapshot.
Only standard library modules are used; importing this file initializes nothing.
"""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import ntpath
from pathlib import Path, PureWindowsPath
import shutil
import sqlite3
import tempfile
import uuid


ITEMS = ("data.db", "voiceprints", "train_samples", "selfcheck_ir.json")
WORKSPACE = Path(__file__).resolve().parents[1]
OFFLINE = "Take an offline snapshot (--source-dir) while legacy is stopped or via SQLite backup."


class MigrationSafetyError(RuntimeError):
    """An operation cannot be guaranteed safe."""


class MigrationConsistencyError(MigrationSafetyError):
    """Voiceprints reference unregistered users."""


def _safe_path(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            raise MigrationSafetyError(f"Links are forbidden: {part}")
        # Python 3.10 on Windows has no Path.is_junction().
        if part.exists() and getattr(part.lstat(), "st_file_attributes", 0) & 0x400:
            raise MigrationSafetyError(f"Reparse points are forbidden: {part}")
    return path


def validate_target_dir(target_dir):
    # Lexical check first: never probe the protected installations, even for stat.
    value = PureWindowsPath(ntpath.abspath(str(target_dir)))
    for protected in (PureWindowsPath("C:/hongwai"), PureWindowsPath("C:/hongwai-next-rustdesk")):
        if value == protected or protected in value.parents:
            raise MigrationSafetyError("Target is inside a protected installation")
    target = _safe_path(target_dir).resolve()
    value = PureWindowsPath(str(target))
    for protected in (PureWindowsPath("C:/hongwai"), PureWindowsPath("C:/hongwai-next-rustdesk")):
        if value == protected or protected in value.parents:
            raise MigrationSafetyError("Target resolves inside a protected installation")
    return target


def _files(root):
    root = _safe_path(root)
    if root.is_file():
        return [root]
    if not root.is_dir():
        raise MigrationSafetyError(f"Not a regular file/directory: {root}")
    result = []
    for child in sorted(root.iterdir()):
        _safe_path(child)
        if child.is_dir():
            result.extend(_files(child))
        elif child.is_file():
            result.append(child)
        else:
            raise MigrationSafetyError(f"Not a regular file: {child}")
    return result


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _copy(source, destination):
    _files(source)  # Validate the entire tree before copying anything.
    if source.is_dir():
        destination.mkdir()
        for child in sorted(source.iterdir()):
            _copy(child, destination / child.name)
    else:
        shutil.copy2(source, destination)
        if sha256(source) != sha256(destination):
            raise MigrationSafetyError(f"Copy hash mismatch: {source}")


def _integrity(conn):
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise MigrationSafetyError("SQLite integrity_check failed. " + OFFLINE)


class _SourceConnection(sqlite3.Connection):
    scratch = None

    def close(self):
        try:
            super().close()
        finally:
            if self.scratch is not None:
                self.scratch.cleanup()
                self.scratch = None


def open_readonly_source_db(db_path, *, strict_legacy_wal=False):
    """Return a query-only connection; caller must close it.

    WAL readers can write shared-memory locks even with mode=ro. After preflight
    we isolate WAL files in a private workspace copy so SQLite never opens the
    original WAL/SHM. The input must be a consistent, quiescent snapshot; hashes
    detect changes during copying, but cannot certify a live multi-file capture.
    """
    db_path = _safe_path(db_path)
    if db_path.is_dir():
        db_path = _resolve_db(db_path)
    with db_path.open("rb") as stream:
        header = stream.read(100)
    wal = _safe_path(Path(str(db_path) + "-wal"))
    shm = _safe_path(Path(str(db_path) + "-shm"))
    wal_mode = len(header) >= 20 and (header[18] == 2 or header[19] == 2)
    if (wal_mode or wal.exists()) and (strict_legacy_wal or wal.exists()):
        if not shm.is_file() or shm.stat().st_size == 0:
            raise MigrationSafetyError(
                "WAL database lacks a nonempty -shm; opening it could require SQLite "
                "to create -shm / recover WAL in the protected directory. " + OFFLINE)
    scratch = None
    conn = None
    try:
        if wal_mode or wal.exists():
            scratch = tempfile.TemporaryDirectory(prefix=".migration-read-", dir=WORKSPACE)
            copied = Path(scratch.name) / "data.db"
            for original, dest in ((db_path, copied), (wal, Path(str(copied) + "-wal")),
                                   (shm, Path(str(copied) + "-shm"))):
                if original.exists():
                    _copy(original, dest)
            db_path = copied
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True,
                               factory=_SourceConnection, timeout=1)
        conn.scratch = scratch
        conn.execute("PRAGMA query_only = ON")
        _integrity(conn)
        return conn
    except (sqlite3.DatabaseError, OSError) as exc:
        raise MigrationSafetyError(f"Read-only SQLite/integrity_check failed: {exc}. {OFFLINE}") from exc
    finally:
        # On success ownership of the private copy passes to the connection.
        import sys
        if sys.exc_info()[0] is not None:
            if conn is not None:
                conn.close()
            elif scratch is not None:
                scratch.cleanup()


def _resolve_db(source):
    for path in (source / "data.db", source / "data" / "data.db"):
        _safe_path(path)
        if path.is_file():
            return path
    raise MigrationSafetyError("Source must contain data.db or data/data.db")


def check_voiceprint_consistency(conn, voiceprints_dir, *, allow_orphans=False):
    users = {row[0] for row in conn.execute("SELECT username FROM users")}
    root = _safe_path(voiceprints_dir)
    files = [] if not root.exists() else [p for p in _files(root) if p.suffix == ".pt"]
    names = {p: p.stem.split("__", 1)[0] for p in files}
    orphans = sorted("voiceprints/" + p.relative_to(root).as_posix()
                     for p in files if names[p] not in users)
    report = {"registered_users": sorted(users),
              "voiceprint_files": sorted("voiceprints/" + p.relative_to(root).as_posix() for p in files),
              "orphan_voiceprints": orphans,
              "users_without_voiceprints": sorted(users - set(names.values()))}
    if orphans and not allow_orphans:
        raise MigrationConsistencyError(f"Orphan voiceprints: {orphans}")
    return report


def _hash_map(root, items):
    return {file.relative_to(root).as_posix(): sha256(file)
            for name in items for file in _files(root / name)}


def _write_json(path, content):
    path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _existing(root):
    return [name for name in ITEMS if (root / name).exists()]


def _preflight_target(target):
    for name in (*ITEMS, "data.db-wal", "data.db-shm", "migration_manifest.json", "rollback_snapshots"):
        path = _safe_path(target / name)
        if path.exists():
            _files(path)
    # A raw DB rollback bundle cannot represent uncheckpointed target commits.
    wal = target / "data.db-wal"
    if wal.exists() and wal.stat().st_size:
        raise MigrationSafetyError("Target has a nonempty WAL; stop target and take a SQLite backup first")


def _snapshot(target):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snapshot = target / "rollback_snapshots" / (stamp + "_" + uuid.uuid4().hex[:12])
    snapshot.mkdir(parents=True)
    existed = _existing(target)
    for name in existed:
        _copy(target / name, snapshot / name)
    _write_json(snapshot / "rollback_manifest.json", {
        "version": 1, "existed_items": existed, "sha256": _hash_map(snapshot, existed)})
    return snapshot


def _remove(path):
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _install(stage, target, existed):
    for name in (*ITEMS, "data.db-wal", "data.db-shm"):
        _remove(target / name)
    for name in existed:
        shutil.move(str(stage / name), str(target / name))


def migrate_from_legacy(*, source_dir=None, legacy_dir=None,
                        target_dir="C:/hongwai-next/data", allow_orphan_voiceprints=False,
                        dry_run=False):
    target = validate_target_dir(target_dir)
    if (source_dir is None) == (legacy_dir is None):
        raise MigrationSafetyError("Choose exactly one of source_dir or legacy_dir")
    source = _safe_path(source_dir if source_dir is not None else legacy_dir).resolve()
    if target == source or target in source.parents or source in target.parents:
        raise MigrationSafetyError("Source and target directories must not overlap")
    db = _resolve_db(source)
    asset_root = db.parent
    _preflight_target(target)
    with closing(open_readonly_source_db(db, strict_legacy_wal=legacy_dir is not None)) as conn:
        report = check_voiceprint_consistency(conn, asset_root / "voiceprints",
                                             allow_orphans=allow_orphan_voiceprints)
        assets = [name for name in ITEMS[1:] if (asset_root / name).exists()]
        for name in assets:
            _files(asset_root / name)
        counts = {name: conn.execute('SELECT COUNT(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
                  for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # Dry runs stage outside target so even a nonexistent target stays absent.
        if not dry_run:
            target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".migration-stage-", dir=WORKSPACE if dry_run else target) as tmp:
            stage = Path(tmp)
            with closing(sqlite3.connect(stage / "data.db")) as dst:
                conn.backup(dst)
                _integrity(dst)
                # This pragma applies ONLY to the new, private staging database.
                dst.execute("PRAGMA journal_mode=DELETE")
            for name in assets:
                _copy(asset_root / name, stage / name)
            manifest = {"version": 1, "source_mode": "source-dir" if source_dir is not None else "legacy-dir",
                        "timestamp": datetime.now(timezone.utc).isoformat(), "counts": counts,
                        "consistency": report, "sha256": _hash_map(stage, ["data.db", *assets]),
                        "rollback_snapshot_dir": None, "dry_run": dry_run}
            if not dry_run:
                snapshot = _snapshot(target)
                manifest["rollback_snapshot_dir"] = str(snapshot)
                try:
                    _install(stage, target, ["data.db", *assets])
                    _write_json(target / "migration_manifest.json", manifest)
                except Exception:
                    rollback_from_snapshot(snapshot, target)
                    raise
            return manifest


def rollback_from_snapshot(snapshot_dir, target_dir, *, dry_run=False):
    target = validate_target_dir(target_dir)
    snapshot = _safe_path(snapshot_dir).resolve()
    try:
        manifest = json.loads(_safe_path(snapshot / "rollback_manifest.json").read_text(encoding="utf-8"))
        existed, hashes = manifest["existed_items"], manifest["sha256"]
        if (manifest.get("version") != 1 or not isinstance(existed, list)
                or any(name not in ITEMS for name in existed) or len(set(existed)) != len(existed)
                or not isinstance(hashes, dict)):
            raise ValueError("Invalid rollback manifest schema")
        actual = _hash_map(snapshot, existed)
        if actual != hashes:
            raise ValueError("Rollback SHA-256 verification failed")
        if _existing(snapshot) != [name for name in ITEMS if name in existed]:
            raise ValueError("Rollback inventory mismatch")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MigrationSafetyError(f"Invalid rollback bundle: {exc}") from exc
    _preflight_target(target)
    if dry_run:
        return manifest
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".rollback-stage-", dir=target) as tmp:
        stage = Path(tmp)
        for name in existed:
            _copy(snapshot / name, stage / name)
        if _hash_map(stage, existed) != hashes:
            raise MigrationSafetyError("Rollback staging SHA-256 verification failed")
        _install(stage, target, existed)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--source-dir", help="Recommended: externally captured consistent snapshot")
    modes.add_argument("--legacy-dir", help="Direct read-only mode with strict WAL preflight")
    modes.add_argument("--rollback", metavar="SNAPSHOT_DIR")
    parser.add_argument("--target-dir", default="C:/hongwai-next/data")
    parser.add_argument("--allow-orphan-voiceprints", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.rollback:
            report = rollback_from_snapshot(args.rollback, args.target_dir, dry_run=args.dry_run)
        else:
            report = migrate_from_legacy(source_dir=args.source_dir, legacy_dir=args.legacy_dir,
                                         target_dir=args.target_dir, dry_run=args.dry_run,
                                         allow_orphan_voiceprints=args.allow_orphan_voiceprints)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except (MigrationSafetyError, sqlite3.DatabaseError, OSError) as exc:
        parser.exit(1, f"Migration refused: {exc}\n")


if __name__ == "__main__":
    main()
