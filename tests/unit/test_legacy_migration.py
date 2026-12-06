"""Migration tests use disposable fixtures inside the isolated workspace only."""

from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts import migrate_from_legacy as migration


TABLES = ("users", "prompts", "ir_codes", "ppt_bindings", "presentation_segments", "settings")


class LegacyMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=migration.WORKSPACE, prefix=".test-migration-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.target = self.root / "target"
        self.source.mkdir()

    def database(self, root, username="alice", wal=False, keep_open=False):
        root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(root / "data.db")
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE users (username TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO users VALUES (?)", (username,))
        for table in TABLES[1:]:
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, value TEXT)")
            conn.executemany(f"INSERT INTO {table} VALUES (?, ?)", [(1, "第一条"), (2, "second")])
        conn.commit()
        if keep_open:
            self.addCleanup(conn.close)
            return conn
        conn.close()

    def assets(self, root, user="alice"):
        (root / "voiceprints").mkdir()
        (root / "voiceprints" / f"{user}__eres2netv2.pt").write_bytes(b"voiceprint fixture\x00")
        (root / "train_samples" / user / "empty").mkdir(parents=True)
        (root / "train_samples" / user / "sample.wav").write_bytes(b"RIFF fixture")
        (root / "selfcheck_ir.json").write_text('["ABCD"]', encoding="utf-8")

    def state(self, root):
        if not root.exists():
            return None
        return {p.relative_to(root).as_posix(): (p.is_dir(), p.stat().st_size,
                    p.stat().st_mtime_ns, None if p.is_dir() else p.read_bytes())
                for p in root.rglob("*")}

    def content(self, root):
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for name in migration.ITEMS if (root / name).exists()
                for p in migration._files(root / name)}

    def rows(self, db):
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in TABLES}

    def test_snapshot_wal_preserves_rows_assets_hashes_and_source(self):
        self.database(self.source, wal=True, keep_open=True)
        self.assets(self.source)
        # WAL contains committed rows not yet present in the main database.
        self.assertGreater((self.source / "data.db-wal").stat().st_size, 0)
        before = self.state(self.source)
        report = migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target)
        self.assertEqual(before, self.state(self.source))
        # Compare through a private read connection, preserving the original WAL.
        with closing(migration.open_readonly_source_db(self.source / "data.db")) as conn:
            expected = {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in TABLES}
        self.assertEqual(self.rows(self.target / "data.db"), expected)
        for name, digest in report["sha256"].items():
            self.assertEqual(migration.sha256(self.target / name), digest)
            if name != "data.db":
                self.assertEqual(migration.sha256(self.source / name), digest)
        self.assertEqual(report["counts"], {t: 1 if t == "users" else 2 for t in TABLES})
        self.assertEqual(json.loads((self.target / "migration_manifest.json").read_text()), report)
        self.assertFalse((self.target / "data.db-wal").exists())
        self.assertFalse((self.target / "data.db-shm").exists())
        self.assertTrue((self.target / "train_samples" / "alice" / "empty").is_dir())
        self.assertEqual(before, self.state(self.source))

    def test_legacy_missing_or_empty_shm_fails_before_connect(self):
        # Copy a live WAL fixture, then remove SHM only in the disposable copy.
        live = self.root / "live"
        self.database(live, wal=True, keep_open=True)
        for path in live.iterdir():
            shutil.copy2(path, self.source / path.name)
        shm = self.source / "data.db-shm"
        shm.unlink()
        for empty in (False, True):
            if empty:
                shm.write_bytes(b"")
            before = self.state(self.source)
            with patch.object(migration.sqlite3, "connect", side_effect=AssertionError("must not connect")):
                with self.assertRaisesRegex(migration.MigrationSafetyError, "offline snapshot"):
                    migration.migrate_from_legacy(legacy_dir=self.source, target_dir=self.target)
            self.assertEqual(before, self.state(self.source))
            self.assertEqual(shm.exists(), empty)
            self.assertFalse(self.target.exists())
        # A WAL sidecar without SHM also fails in snapshot mode.
        with self.assertRaises(migration.MigrationSafetyError):
            migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target)

    def test_legacy_readonly_wal_and_rollback_journal(self):
        for wal in (False, True):
            with self.subTest(wal=wal):
                source = self.root / str(wal)
                self.database(source, wal=wal, keep_open=wal)
                before = self.state(source)
                report = migration.migrate_from_legacy(legacy_dir=source, target_dir=self.target)
                self.assertEqual(report["source_mode"], "legacy-dir")
                self.assertEqual(before, self.state(source))

    def test_header_only_wal_snapshot_is_isolated_but_legacy_refused(self):
        self.database(self.source, wal=True)
        self.assertEqual((self.source / "data.db").read_bytes()[18:20], b"\x02\x02")
        before = self.state(self.source)
        with self.assertRaises(migration.MigrationSafetyError):
            migration.migrate_from_legacy(legacy_dir=self.source, target_dir=self.target)
        migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target)
        self.assertEqual(before, self.state(self.source))

    def test_source_code_and_query_only(self):
        code = Path(migration.__file__).read_text(encoding="utf-8")
        self.assertNotIn("immutable=" + "1", code)
        self.assertNotIn("app" + ".storage", code)
        self.database(self.source)
        with closing(migration.open_readonly_source_db(self.source / "data.db")) as conn:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone(), (1,))
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM users")

    def test_corrupt_db_target_unchanged(self):
        (self.source / "data.db").write_bytes(b"not SQLite" * 1024)
        self.target.mkdir()
        (self.target / "selfcheck_ir.json").write_bytes(b"old")
        before = self.state(self.target)
        with self.assertRaisesRegex(migration.MigrationSafetyError, "integrity_check"):
            migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target)
        self.assertEqual(before, self.state(self.target))

    def test_orphans_fail_closed_or_explicitly_allowed(self):
        self.database(self.source)
        self.assets(self.source, "unknown")
        before = self.state(self.source)
        with self.assertRaises(migration.MigrationConsistencyError):
            migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target)
        self.assertFalse(self.target.exists())
        report = migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target,
                                               allow_orphan_voiceprints=True)
        self.assertEqual(report["consistency"]["orphan_voiceprints"], ["voiceprints/unknown__eres2netv2.pt"])
        self.assertEqual(report["consistency"]["users_without_voiceprints"], ["alice"])
        self.assertEqual(before, self.state(self.source))

    def test_legacy_voiceprint_names_and_missing_voiceprints(self):
        self.database(self.source)
        (self.source / "voiceprints").mkdir()
        (self.source / "voiceprints" / "alice.pt").write_bytes(b"old format")
        with closing(migration.open_readonly_source_db(self.source / "data.db")) as conn:
            report = migration.check_voiceprint_consistency(conn, self.source / "voiceprints")
        self.assertEqual(report["users_without_voiceprints"], [])
        self.assertEqual(report["voiceprint_files"], ["voiceprints/alice.pt"])

    def test_rollback_restores_exact_bytes_and_removes_new_items(self):
        self.database(self.source)
        self.assets(self.source)
        self.database(self.target, "original")
        (self.target / "voiceprints").mkdir()
        (self.target / "voiceprints" / "original.pt").write_bytes(b"original bytes")
        original = self.content(self.target)
        # Empty stale sidecars must be removed on replacement.
        (self.target / "data.db-wal").touch()
        (self.target / "data.db-shm").touch()
        report = migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target)
        self.assertEqual(self.rows(self.target / "data.db")["users"], [("alice",)])
        snapshot = Path(report["rollback_snapshot_dir"])
        manifest = json.loads((snapshot / "rollback_manifest.json").read_text())
        self.assertEqual(manifest["existed_items"], ["data.db", "voiceprints"])
        migration.rollback_from_snapshot(snapshot, self.target)
        self.assertEqual(self.content(self.target), original)
        self.assertFalse((self.target / "train_samples").exists())
        self.assertFalse((self.target / "selfcheck_ir.json").exists())
        self.assertFalse((self.target / "data.db-wal").exists())
        (snapshot / "voiceprints" / "original.pt").write_bytes(b"tampered")
        before = self.state(self.target)
        with self.assertRaisesRegex(migration.MigrationSafetyError, "SHA-256"):
            migration.rollback_from_snapshot(snapshot, self.target)
        self.assertEqual(before, self.state(self.target))

    def test_rollback_empty_previous_state(self):
        self.database(self.source)
        report = migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target)
        migration.rollback_from_snapshot(report["rollback_snapshot_dir"], self.target)
        self.assertEqual(self.content(self.target), {})

    def test_dry_run_and_nested_source_layout(self):
        self.database(self.source / "data")
        self.assets(self.source / "data")
        before = self.state(self.source)
        report = migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target, dry_run=True)
        self.assertFalse(self.target.exists())
        self.assertEqual(before, self.state(self.source))
        self.assertIn("data.db", report["sha256"])
        self.assertIsNone(report["rollback_snapshot_dir"])
        with redirect_stdout(io.StringIO()) as out:
            migration.main(["--source-dir", str(self.source), "--target-dir", str(self.target), "--dry-run"])
        self.assertTrue(json.loads(out.getvalue())["dry_run"])

    def test_protected_target_rejected_without_filesystem_access(self):
        for path in ("C:/hongwai", "C:/hongwai/data", "C:/hongwai-next-rustdesk/data",
                     "c:/HONGWAI/data", "C:/hongwai-next/../hongwai/data"):
            with self.subTest(path=path), patch.object(migration, "_safe_path", side_effect=AssertionError("no stat")):
                with self.assertRaises(migration.MigrationSafetyError):
                    migration.migrate_from_legacy(source_dir=self.source, target_dir=path)
                with self.assertRaises(migration.MigrationSafetyError):
                    migration.rollback_from_snapshot(self.source, path)

    def test_malformed_rollback_manifest_cannot_traverse(self):
        snapshot = self.root / "snapshot"
        snapshot.mkdir()
        for manifest in ({"version": 1, "existed_items": ["../escape"], "sha256": {}},
                         {"version": 1, "existed_items": [], "sha256": {"../escape": "0" * 64}}, {}):
            (snapshot / "rollback_manifest.json").write_text(json.dumps(manifest))
            with self.assertRaises(migration.MigrationSafetyError):
                migration.rollback_from_snapshot(snapshot, self.target)
            self.assertFalse(self.target.exists())

    def test_symlink_source_refused(self):
        self.database(self.source)
        (self.source / "voiceprints").mkdir()
        real = self.root / "alice.pt"
        real.write_bytes(b"fixture")
        link = self.source / "voiceprints" / "alice.pt"
        try:
            link.symlink_to(real)
        except OSError:
            # Windows hosts without symlink privilege still exercise rejection.
            with patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaises(migration.MigrationSafetyError):
                    migration._safe_path(link)
        else:
            with self.assertRaises(migration.MigrationSafetyError):
                migration.migrate_from_legacy(source_dir=self.source, target_dir=self.target)
        self.assertFalse(self.target.exists())

    def test_readonly_sqlite_error_never_falls_back(self):
        self.database(self.source)
        with patch.object(migration.sqlite3, "connect", side_effect=sqlite3.OperationalError("locked")) as connect:
            with self.assertRaisesRegex(migration.MigrationSafetyError, "offline snapshot"):
                migration.open_readonly_source_db(self.source / "data.db")
            self.assertEqual(connect.call_count, 1)
            self.assertIn("?mode=ro", connect.call_args.args[0])
            self.assertTrue(connect.call_args.kwargs["uri"])


if __name__ == "__main__":
    unittest.main()
