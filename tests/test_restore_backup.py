"""Restore safety against actual SQLite files in explicit temporary directories."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import app
import backup
from inventory import InventoryStore
import restore_backup
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class RestoreBackupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-restore-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        environment = patch.dict(os.environ, {"LOCALAPPDATA": str(self.directory / "appdata")})
        environment.start()
        self.addCleanup(environment.stop)
        self.source = self.directory / "検証用 バックアップ.sqlite3"
        self.target = self.directory / "復元 在庫.sqlite3"
        working = self.directory / "working.sqlite3"
        with closing(InventoryStore(working)) as store:
            store.add_product("A", "旧商品名", 6, 2)
            store.add_product("B", "在庫ゼロ", 12, 0)
            store.receive("A", 2, 1)
            receipt = store.list_stock_history(kind="receipt").items[0]
            store.update_product("A", "新商品名", 6, 3)
            store.ship("A", 3)
            shipment = store.list_stock_history(kind="shipment").items[0]
            store.cancel_shipment(shipment.id)
            store.cancel_receipt(receipt.id)
            store.adjust_stock("A", 5, "OTHER")
        # Build a new test backup with SQLite's API, never a raw live-DB copy.
        with closing(sqlite3.connect(working)) as source, \
                closing(sqlite3.connect(self.source)) as destination:
            source.backup(destination)
        self.source_bytes = self.source.read_bytes()

    def assert_no_partial(self):
        self.assertFalse(os.path.lexists(self.target))
        self.assertEqual(list(self.directory.glob(".inventory-restore-*")), [])

    def test_restore_preserves_all_data_schema_version_and_backup_bytes(self):
        expected = backup.validate_database(self.source)
        original_files = set(self.directory.iterdir())
        self.assertEqual(restore_backup.restore_database(self.source, self.target), self.target)
        self.assertEqual(backup.validate_database(self.target), expected)
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assertEqual(set(self.directory.iterdir()), original_files | {self.target})
        self.assertEqual(list(self.directory.glob(".inventory-restore-*")), [])
        with closing(InventoryStore(self.target)) as store:
            self.assertEqual([(p.code, p.name, p.stock) for p in store.list_products()],
                             [("A", "新商品名", 5), ("B", "在庫ゼロ", 0)])
            self.assertEqual(len(store.list_stock_history().items), 5)
            self.assertEqual(store._connection.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_existing_target_is_never_opened_or_overwritten(self):
        self.target.write_bytes(b"existing database must survive")
        with patch("restore_backup.schema._connect", side_effect=AssertionError("must not connect")):
            with self.assertRaises(restore_backup.RestoreError):
                restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b"existing database must survive")
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    def test_each_existing_destination_sidecar_is_refused_without_modification(self):
        for suffix in restore_backup.SIDECAR_SUFFIXES:
            with self.subTest(suffix=suffix):
                sidecar = Path(str(self.target) + suffix)
                sidecar.write_bytes(b"do not remove")
                with patch("restore_backup.schema._connect", side_effect=AssertionError("must not connect")):
                    with self.assertRaises(restore_backup.RestoreError):
                        restore_backup.restore_database(self.source, self.target)
                self.assertEqual(sidecar.read_bytes(), b"do not remove")
                self.assert_no_partial()
                sidecar.unlink()
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    def test_same_source_and_destination_is_refused(self):
        with self.assertRaises(restore_backup.RestoreError):
            restore_backup.restore_database(self.source, self.source)
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_ambiguous_target_cannot_bypass_canonical_sidecars(self):
        for tail in (".", " "):
            for suffix in restore_backup.SIDECAR_SUFFIXES:
                with self.subTest(tail=tail, suffix=suffix):
                    sidecar = Path(str(self.target) + suffix)
                    sidecar.write_bytes(b"canonical sidecar must survive")
                    try:
                        with self.assertRaises(restore_backup.RestoreError):
                            restore_backup.restore_database(self.source, str(self.target) + tail)
                        self.assert_no_partial()
                        self.assertEqual(sidecar.read_bytes(), b"canonical sidecar must survive")
                        self.assertEqual(self.source.read_bytes(), self.source_bytes)
                    finally:
                        if self.target.exists():
                            self.target.unlink()
                        sidecar.unlink()

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_ambiguous_components_are_rejected_before_path_resolution(self):
        bad_paths = [str(self.target) + tail for tail in (".", " ")]
        for name in ("folder.", "folder ", ".", ".."):
            bad_paths.append(str(self.directory) + "\\" + name + "\\restored.sqlite3")
        for value in bad_paths:
            with self.subTest(value=value), \
                    patch("restore_backup.schema._connect", side_effect=AssertionError("must not connect")):
                with self.assertRaises(restore_backup.RestoreError):
                    restore_backup.restore_database(self.source, value)
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assert_no_partial()

    def test_relative_source_and_relative_destination_are_refused_before_connecting(self):
        for source, target in ((Path("backup.sqlite3"), self.target),
                               (self.source, Path("restored.sqlite3"))):
            with self.subTest(source=source, target=target):
                with patch("restore_backup.schema._connect", side_effect=AssertionError("must not connect")):
                    with self.assertRaises(restore_backup.RestoreError):
                        restore_backup.restore_database(source, target)
                self.assert_no_partial()

    def test_missing_source_does_not_create_a_source_or_target(self):
        missing = self.directory / "missing.sqlite3"
        with self.assertRaises(restore_backup.RestoreError):
            restore_backup.restore_database(missing, self.target)
        self.assertFalse(missing.exists())
        self.assert_no_partial()

    def test_corrupt_source_is_refused_and_unchanged(self):
        self.source.write_bytes(b"not a sqlite database")
        before = self.source.read_bytes()
        with self.assertRaises(sqlite3.Error):
            restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), before)
        self.assert_no_partial()

    def test_legacy_source_is_refused_without_migration(self):
        self.source.unlink()
        with closing(sqlite3.connect(self.source)) as connection, connection:
            connection.execute(schema.PRODUCTS_SQL)
            connection.execute("INSERT INTO products VALUES ('OLD', '旧DB', 6, 0, 9)")
        before = self.source.read_bytes()
        with patch("schema.migrate_database", side_effect=AssertionError("must not migrate")):
            with self.assertRaises(sqlite3.Error):
                restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), before)
        self.assert_no_partial()

    def test_unsupported_version_is_refused_without_modification(self):
        with closing(sqlite3.connect(self.source)) as connection, connection:
            connection.execute("PRAGMA user_version = 99")
        before = self.source.read_bytes()
        with self.assertRaises(schema.UnsupportedSchemaError):
            restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), before)
        self.assert_no_partial()

    def test_schema_tampering_is_refused(self):
        with closing(sqlite3.connect(self.source)) as connection, connection:
            connection.execute("DROP TRIGGER stock_movements_no_update")
        before = self.source.read_bytes()
        with self.assertRaises(sqlite3.Error):
            restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), before)
        self.assert_no_partial()

    def test_stock_history_mismatch_is_refused(self):
        with closing(sqlite3.connect(self.source)) as connection, connection:
            connection.execute("UPDATE products SET stock = stock + 1 WHERE code = 'A'")
        before = self.source.read_bytes()
        with self.assertRaises(sqlite3.Error):
            restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), before)
        self.assert_no_partial()

    def test_failure_during_copy_leaves_no_final_database(self):
        def fail_copy(_connection, staged):
            staged.write_bytes(b"incomplete backup")
            raise OSError("injected full disk")

        with patch("restore_backup.backup.copy_snapshot", side_effect=fail_copy):
            with self.assertRaises(OSError):
                restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assert_no_partial()

    def test_validation_failure_never_publishes_database(self):
        real_validate = backup.validate_database

        def fail_validation(path):
            actual = real_validate(path)
            if Path(path).name == "database.partial":
                raise schema.SchemaError("injected final validation failure")
            return actual

        with patch("restore_backup.backup.validate_database", side_effect=fail_validation):
            with self.assertRaises(schema.SchemaError):
                restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assert_no_partial()

    def test_valid_but_different_snapshot_is_refused(self):
        real_copy = backup.copy_snapshot

        def change_restored_master(connection, staged):
            result = real_copy(connection, staged)
            with closing(sqlite3.connect(staged)) as changed, changed:
                changed.execute("UPDATE products SET name = 'unexpected' WHERE code = 'A'")
            return result

        with patch("restore_backup.backup.copy_snapshot", side_effect=change_restored_master):
            with self.assertRaises(restore_backup.RestoreError):
                restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assert_no_partial()

    def test_target_created_at_publication_is_never_overwritten(self):
        operation = "rename" if os.name == "nt" else "link"
        real_publish = getattr(os, operation)

        def competing_publish(staged, target):
            Path(target).write_bytes(b"another process won")
            return real_publish(staged, target)

        with patch("restore_backup.os." + operation, side_effect=competing_publish):
            with self.assertRaises(FileExistsError):
                restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b"another process won")
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assertEqual(list(self.directory.glob(".inventory-restore-*")), [])

    def test_sidecar_created_after_copy_is_detected_before_publication(self):
        real_copy = backup.copy_snapshot
        sidecar = Path(str(self.target) + "-wal")

        def competing_copy(connection, staged):
            result = real_copy(connection, staged)
            sidecar.write_bytes(b"new live WAL")
            return result

        with patch("restore_backup.backup.copy_snapshot", side_effect=competing_copy):
            with self.assertRaises(restore_backup.RestoreError):
                restore_backup.restore_database(self.source, self.target)
        self.assert_no_partial()
        self.assertEqual(sidecar.read_bytes(), b"new live WAL")
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    def test_unsupported_publication_fails_safely_without_overwrite_fallback(self):
        operation = "rename" if os.name == "nt" else "link"
        with patch("restore_backup.os." + operation, side_effect=OSError("publication denied")), \
                patch("restore_backup.os.replace", side_effect=AssertionError("unsafe fallback")):
            with self.assertRaises(OSError):
                restore_backup.restore_database(self.source, self.target)
        self.assert_no_partial()
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    def test_dangling_destination_symlink_is_refused(self):
        try:
            self.target.symlink_to(self.directory / "missing-link-target.sqlite3")
        except OSError as exc:
            if os.name == "nt" and exc.winerror == 1314:
                self.skipTest(f"file symlink privilege unavailable: winerror={exc.winerror}; {exc}")
            raise
        with self.assertRaises(restore_backup.RestoreError):
            restore_backup.restore_database(self.source, self.target)
        self.assertTrue(self.target.is_symlink())
        self.assertFalse(self.target.exists())

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_windows_special_names_are_refused_before_any_filesystem_access(self):
        spellings = (r"\\?\C:\data\restored.sqlite3", r"\\.\C:\data\restored.sqlite3",
                     r"\??\C:\data\restored.sqlite3", "//?/C:/data/restored.sqlite3",
                     str(self.target) + ":stream", str(self.directory / "NUL.sqlite3"),
                     str(self.directory / "COM1.sqlite3"), str(self.directory / "bad?.sqlite3"),
                     str(self.directory / "bad\t.sqlite3"), r"\\\server\share\restored.sqlite3")
        for value in spellings:
            for source, target in ((value, self.target), (self.source, value)):
                with self.subTest(value=value, source=source), \
                        patch("restore_backup.Path.resolve", side_effect=AssertionError("must not resolve")):
                    with self.assertRaises(restore_backup.RestoreError):
                        restore_backup.restore_database(source, target)
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_ordinary_drive_and_unc_paths_are_accepted_lexically_without_network_access(self):
        for value in (str(self.target), str(self.target).replace("\\", "/"),
                      r"\\server\share\日本語 内部空白\復元.sqlite3"):
            with self.subTest(value=value):
                self.assertEqual(restore_backup._absolute_path(value, "復元先"), Path(value))

    @unittest.skipUnless(os.name == "nt", "Windows reserved device names")
    def test_reserved_devices_with_stem_spaces_or_console_names_are_refused(self):
        for name in ("NUL .txt", "CON .sqlite3", "COM1 .sqlite3", "LPT9 .sqlite3",
                     "CONIN$", "CONOUT$", "conin$.sqlite3", "CONOUT$ .txt"):
            path = self.directory / name
            with self.subTest(name=name), \
                    patch("restore_backup.Path.resolve", side_effect=AssertionError("must not resolve")):
                with self.assertRaises(restore_backup.RestoreError):
                    restore_backup.restore_database(self.source, path)
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assert_no_partial()

    @unittest.skipUnless(os.name == "nt", "Windows junction test")
    def test_junction_parent_checks_actual_destination_sidecars(self):
        import _winapi

        outside = self.directory / "junction-target"
        outside.mkdir()
        link = self.directory / "junction"
        _winapi.CreateJunction(str(outside), str(link))
        try:
            target = outside / "復元.sqlite3"
            sidecar = Path(str(target) + "-wal")
            sidecar.write_bytes(b"keep actual destination WAL")
            with self.assertRaises(restore_backup.RestoreError):
                restore_backup.restore_database(self.source, link / target.name)
            self.assertFalse(target.exists())
            self.assertEqual(sidecar.read_bytes(), b"keep actual destination WAL")
            self.assertEqual(self.source.read_bytes(), self.source_bytes)
        finally:
            # Remove only this junction; never recurse through its target.
            os.rmdir(link)
        self.assertTrue(outside.is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows symlink errors")
    def test_symlink_test_only_skips_the_specific_privilege_error(self):
        for error in (OSError(13, "injected denial", None, 5),
                      OSError(2, "injected missing path", None, 2),
                      NotImplementedError("injected unsupported operation")):
            with self.subTest(error=error), patch.object(Path, "symlink_to", side_effect=error):
                with self.assertRaises(type(error)) as caught:
                    self.test_dangling_destination_symlink_is_refused()
                self.assertIs(caught.exception, error)
        privilege = OSError(13, "injected missing privilege", None, 1314)
        with patch.object(Path, "symlink_to", side_effect=privilege):
            with self.assertRaisesRegex(unittest.SkipTest, "winerror=1314.*injected missing privilege"):
                self.test_dangling_destination_symlink_is_refused()

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_cli_retains_raw_ambiguous_component_for_validation(self):
        target = str(self.directory) + "\\.\\cli-restored.sqlite3"
        with redirect_stderr(io.StringIO()), \
                patch("restore_backup.schema._connect", side_effect=AssertionError("must not connect")):
            self.assertEqual(restore_backup.main(["--source", str(self.source), "--target", target]), 1)
        self.assertFalse((self.directory / "cli-restored.sqlite3").exists())

    def test_source_sidecars_are_refused_without_readonly_wal_side_effects(self):
        sidecar = Path(str(self.source) + "-journal")
        sidecar.write_bytes(b"do not recover")
        with patch("restore_backup.schema._connect", side_effect=AssertionError("must not connect")):
            with self.assertRaises(restore_backup.RestoreError):
                restore_backup.restore_database(self.source, self.target)
        self.assertEqual(sidecar.read_bytes(), b"do not recover")
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assert_no_partial()

    def test_exclusively_locked_source_times_out_without_creating_target(self):
        with closing(sqlite3.connect(self.source)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            with patch("schema.BUSY_TIMEOUT_MS", 80):
                with self.assertRaises(sqlite3.Error):
                    restore_backup.restore_database(self.source, self.target)
            writer.rollback()
        self.assert_no_partial()
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    def test_wal_header_is_refused_without_creating_source_sidecars(self):
        with closing(sqlite3.connect(self.source)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
        before = self.source.read_bytes()
        original_files = set(self.directory.iterdir())
        with patch("restore_backup.schema._connect", side_effect=AssertionError("must not connect")):
            with self.assertRaises(schema.MigrationRequiredError):
                restore_backup.restore_database(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(set(self.directory.iterdir()), original_files)
        self.assert_no_partial()

    def test_readonly_connections_are_used_for_source_and_validation(self):
        real_connect = schema._connect
        connections = []

        def record_connect(path, mode):
            connections.append((Path(path).resolve(), mode))
            return real_connect(path, mode)

        with patch("schema._connect", side_effect=record_connect):
            restore_backup.restore_database(self.source, self.target)
        source_modes = [mode for path, mode in connections if path == self.source]
        self.assertTrue(source_modes)
        self.assertEqual(set(source_modes), {"ro"})
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    def test_restored_database_starts_through_explicit_db_path(self):
        restore_backup.restore_database(self.source, self.target)

        def inspect_store(store, **_kwargs):
            self.assertEqual(store.get_product("A").stock, 5)
            self.assertEqual(len(store.list_stock_history().items), 5)
            return Mock()

        def temporary_manager(*args, **kwargs):
            return backup.BackupManager(*args, **kwargs)

        with patch("app.InventoryApp", side_effect=inspect_store) as gui, \
                patch("app.BackupManager", side_effect=temporary_manager):
            with patch("app.prepare_database", return_value=self.target):
                self.assertEqual(app.main([]), 0)
        gui.assert_called_once()

    def test_cli_requires_both_paths_and_reports_failure_without_target(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                restore_backup.main([])
        self.assertEqual(raised.exception.code, 2)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(restore_backup.main(["--source", "relative.sqlite3",
                                                  "--target", str(self.target)]), 1)
        self.assertIn("絶対パス", stderr.getvalue())
        self.assert_no_partial()

    def test_cli_restores_an_actual_database(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(restore_backup.main(["--source", str(self.source),
                                                  "--target", str(self.target)]), 0)
        self.assertIn(str(self.target), stdout.getvalue())
        self.assertEqual(backup.validate_database(self.target), backup.validate_database(self.source))


if __name__ == "__main__":
    unittest.main()
