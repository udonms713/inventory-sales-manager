"""Verified backup behavior using only newly created temporary SQLite databases."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid

import backup
from inventory import InventoryStore
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class BackupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-backup-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "source.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("A", "旧商品", 6, 2)
        self.store.receive("A", 1, 2)
        self.store.ship("A", 1)
        self.store.update_product("A", "現在の商品", 12, 3)
        self.root = self.directory / "backups"
        self.state_root = self.directory / "state"
        self.manager = self.manager_for()

    def manager_for(self, *, database=None, root=None, secondary=None):
        return backup.BackupManager(database or self.database, root or self.root,
                                    secondary, state_root=self.state_root)

    def files(self, manager=None):
        manager = manager or self.manager
        return list(manager.directory.glob("*.sqlite3")) if manager.directory.exists() else []

    def test_verified_snapshot_preserves_all_rows_stock_schema_and_version(self):
        before = backup.validate_database(self.database)
        bytes_before = self.database.read_bytes()
        result = self.manager.run(trigger="startup")
        self.assertTrue(result.success, result.message)
        self.assertFalse(result.skipped)
        self.assertEqual(backup.validate_database(result.path), before)
        self.assertEqual(self.database.read_bytes(), bytes_before)
        self.assertEqual(before["version"], schema.SCHEMA_VERSION)
        self.assertEqual(before["history_counts"], {"product_revisions": 2, "stock_movements": 2})
        self.assertTrue(self.manager._pattern.fullmatch(result.path.name))
        self.assertNotEqual(result.path.parent, self.database.parent)
        self.assertFalse(list(self.manager.directory.glob(".pending-*")))

    def test_constructor_has_no_filesystem_mutations_or_database_connections(self):
        root = self.directory / "uncreated"
        state = self.directory / "uncreated-state"
        with patch("schema._connect", side_effect=AssertionError("must not connect")):
            manager = backup.BackupManager(self.database, root, state_root=state)
        self.assertFalse(root.exists())
        self.assertFalse(state.exists())
        self.assertIn("未作成", manager.describe_status())

    def test_automatic_unchanged_skip_is_verified_and_survives_restart(self):
        first = self.manager.run()
        restarted = self.manager_for()
        with patch("backup.validate_database", wraps=backup.validate_database) as validate:
            skipped = restarted.run(trigger="shutdown")
        self.assertTrue(skipped.success, skipped.message)
        self.assertTrue(skipped.skipped)
        self.assertEqual(skipped.path, first.path)
        self.assertEqual(skipped.created_at, first.created_at)
        validate.assert_called_once_with(first.path)
        self.assertEqual(len(self.files()), 1)
        self.assertIn("省略", restarted.describe_status())

    def test_manual_backup_always_creates_and_is_marked_manual(self):
        results = [self.manager.run(manual=True, trigger="manual") for _ in range(2)]
        self.assertTrue(all(result.success and not result.skipped for result in results))
        self.assertNotEqual(results[0].path, results[1].path)
        self.assertTrue(all("-manual-" in result.path.name for result in results))

    def test_receipt_and_master_updates_create_new_backups(self):
        first = self.manager.run()
        self.store.receive("A", 0, 1)
        second = self.manager.run()
        self.store.update_product("A", "変更後", 12, 3)
        third = self.manager.run()
        self.assertTrue(all(result.success and not result.skipped for result in (first, second, third)))
        self.assertEqual(len(self.files()), 3)

    def test_full_digest_detects_product_change_without_new_history_ids(self):
        first = self.manager.run()
        with self.store._connection:
            self.store._connection.execute("UPDATE products SET name = '外部変更' WHERE code = 'A'")
        second = self.manager.run()
        self.assertTrue(second.success, second.message)
        self.assertFalse(second.skipped)
        before, after = backup.validate_database(first.path), backup.validate_database(second.path)
        self.assertEqual(before["revision_max"], after["revision_max"])
        self.assertEqual(before["movement_max"], after["movement_max"])
        self.assertNotEqual(before["digest"], after["digest"])

    def test_net_zero_receipt_reversal_is_detected(self):
        first = self.manager.run()
        self.store.receive("A", 0, 1)
        receipt_id = self.store.list_stock_history().items[0].id
        self.store.cancel_receipt(receipt_id)
        second = self.manager.run()
        self.assertTrue(second.success, second.message)
        self.assertFalse(second.skipped)
        self.assertEqual(backup.validate_database(first.path)["products"],
                         backup.validate_database(second.path)["products"])
        self.assertNotEqual(backup.validate_database(first.path)["digest"],
                            backup.validate_database(second.path)["digest"])

    def test_missing_or_corrupt_last_backup_cannot_be_skipped(self):
        first = self.manager.run()
        first.path.unlink()
        second = self.manager.run()
        self.assertTrue(second.success, second.message)
        self.assertFalse(second.skipped)
        second.path.write_bytes(b"not a database")
        third = self.manager.run()
        self.assertTrue(third.success, third.message)
        self.assertFalse(third.skipped)

    def test_copy_failure_keeps_previous_success_and_is_persisted(self):
        first = self.manager.run()
        self.store.receive("A", 0, 1)
        with patch("backup.copy_snapshot", side_effect=sqlite3.OperationalError("disk full")):
            failed = self.manager.run(trigger="shutdown")
        self.assertFalse(failed.success)
        self.assertEqual(failed.stage, "creation")
        self.assertTrue(first.path.exists())
        restarted = self.manager_for()
        self.assertIn("失敗", restarted.describe_status())
        self.assertIn(first.created_at, restarted.describe_status())
        result = restarted.run()
        self.assertTrue(result.success, result.message)
        self.assertFalse(result.skipped)

    def test_primary_unavailable_failure_state_is_saved_separately(self):
        first = self.manager.run()
        prepare = backup._directory

        def inaccessible(path):
            if path == self.manager.directory:
                raise PermissionError("primary unavailable")
            return prepare(path)

        with patch("backup._directory", side_effect=inaccessible):
            failed = self.manager.run(trigger="shutdown")
        self.assertFalse(failed.success)
        self.assertEqual(failed.stage, "creation")
        self.assertIn("作成", failed.message)
        restarted = self.manager_for()
        self.assertIn("primary unavailable", restarted.describe_status())
        self.assertIn(first.created_at, restarted.describe_status())
        self.assertEqual(restarted._state["last_success"]["path"], str(first.path))
        self.assertFalse(restarted.run().skipped)

    def test_independent_copy_validation_failure_publishes_nothing(self):
        before = self.database.read_bytes()
        with patch("backup.validate_database", side_effect=schema.SchemaError("injected validation")):
            failed = self.manager.run()
        self.assertFalse(failed.success)
        self.assertEqual(failed.stage, "validation")
        self.assertEqual(self.files(), [])
        self.assertFalse(list(self.manager.directory.glob(".pending-*")))
        self.assertEqual(self.database.read_bytes(), before)

    def test_valid_but_different_snapshot_is_rejected(self):
        validate = backup.validate_database

        def changed(path):
            snapshot = validate(path)
            snapshot["digest"] = "0" * 64
            return snapshot

        with patch("backup.validate_database", side_effect=changed):
            failed = self.manager.run()
        self.assertFalse(failed.success)
        self.assertEqual(failed.stage, "validation")
        self.assertEqual(self.files(), [])

    def test_stock_history_mismatch_is_rejected_without_pruning(self):
        first = self.manager.run()
        with self.store._connection:
            self.store._connection.execute("UPDATE products SET stock = stock + 1 WHERE code = 'A'")
        failed = self.manager.run()
        self.assertFalse(failed.success)
        self.assertEqual(failed.stage, "validation")
        self.assertEqual(self.files(), [first.path])

    def test_legacy_unsupported_and_corrupt_inputs_are_rejected_without_mutation(self):
        for kind in ("legacy", "unsupported", "corrupt"):
            with self.subTest(kind=kind):
                path = self.directory / (kind + ".sqlite3")
                if kind == "corrupt":
                    path.write_bytes(b"bad db")
                else:
                    with sqlite3.connect(path) as connection:
                        connection.execute(schema.PRODUCTS_SQL)
                        if kind == "unsupported":
                            connection.execute("PRAGMA user_version = 99")
                    connection.close()
                before = path.read_bytes()
                manager = self.manager_for(database=path)
                self.assertFalse(manager.run().success)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.files(manager), [])

    def test_missing_source_is_not_created(self):
        path = self.directory / "absent.sqlite3"
        self.assertFalse(self.manager_for(database=path).run().success)
        self.assertFalse(path.exists())

    def test_wal_backup_pins_snapshot_while_another_connection_writes(self):
        self.store._connection.execute("PRAGMA journal_mode = WAL")
        expected = backup.validate_database(self.database)
        capture = backup.snapshot_connection
        wrote = False

        def concurrent_write(connection):
            nonlocal wrote
            snapshot = capture(connection)
            if not wrote:
                wrote = True
                self.store.receive("A", 0, 3)
            return snapshot

        with patch("backup.snapshot_connection", side_effect=concurrent_write):
            result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertEqual(backup.validate_database(result.path), expected)
        self.assertNotEqual(backup.validate_database(self.database), expected)
        self.assertEqual(self.store._connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertFalse(Path(str(result.path) + "-wal").exists())
        self.assertFalse(Path(str(result.path) + "-shm").exists())
        next_result = self.manager.run()
        self.assertTrue(next_result.success, next_result.message)
        self.assertFalse(next_result.skipped)

    def test_real_exclusive_lock_reports_busy_without_partial_backup(self):
        locker = sqlite3.connect(self.database)
        self.addCleanup(locker.close)
        locker.execute("BEGIN EXCLUSIVE")
        try:
            with patch("schema.BUSY_TIMEOUT_MS", 30):
                result = self.manager.run()
            self.assertFalse(result.success)
            self.assertIn(schema.DB_BUSY_MESSAGE, result.message)
            self.assertEqual(self.files(), [])
        finally:
            locker.rollback()

    def test_three_day_warning_and_skip_do_not_reset_last_success(self):
        moment = datetime(2026, 10, 25, 10, tzinfo=schema.JST)
        with patch("backup._now", return_value=moment):
            first = self.manager.run()
        with patch("backup._now", return_value=moment + timedelta(days=3)):
            result = self.manager.run()
            status = self.manager.describe_status()
        self.assertTrue(result.skipped)
        self.assertEqual(result.created_at, first.created_at)
        self.assertIn("3日以上", status)
        self.assertIn("保護確認済み", status)

    def test_malformed_state_is_warning_and_forces_new_backup(self):
        self.manager.run()
        for wrong in ({"db_id": self.manager.db_id, "last_success": "bad"},
                      {"db_id": self.manager.db_id, "last_attempt": {"success": True, "message": []}},
                      {"db_id": self.manager.db_id, "last_success": {
                          "path": "bad", "created_at": "2026-01-01", "snapshot": {}, "sha256": "bad"}}):
            with self.subTest(state=wrong):
                self.manager.state_path.write_text(json.dumps(wrong), encoding="utf-8")
                restarted = self.manager_for()
                self.assertIn("警告", restarted.describe_status())
                result = restarted.run()
                self.assertTrue(result.success, result.message)
                self.assertFalse(result.skipped)

    def test_secondary_constructor_is_explicitly_retired_without_access(self):
        secondary = self.directory / "secondary"
        secondary.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "廃止"):
            self.manager_for(secondary=secondary)
        self.assertEqual(secondary.read_text(encoding="utf-8"), "keep")
        self.assertFalse(self.manager.state_path.exists())

    def test_legacy_secondary_error_does_not_repeat_primary_or_warning(self):
        first = self.manager.run()
        self.manager._state["last_attempt"]["secondary_error"] = "old unavailable USB"
        self.manager._save_state()
        second = self.manager_for().run()
        self.assertTrue(second.success)
        self.assertTrue(second.skipped)
        self.assertEqual(second.path, first.path)
        manager = self.manager_for()
        self.assertNotIn("old unavailable USB", manager.describe_status())
        self.assertEqual(manager._state["legacy_secondary"]["last_attempt"]["secondary_error"], "old unavailable USB")

    def test_same_named_databases_get_separate_management_areas(self):
        other_directory = self.directory / "other"
        other_directory.mkdir()
        other_path = other_directory / self.database.name
        other = InventoryStore(other_path)
        self.addCleanup(other.close)
        other.add_product("B", "別店舗", 1, 0)
        other_manager = self.manager_for(database=other_path)
        self.assertNotEqual(self.manager.directory, other_manager.directory)
        self.assertNotEqual(self.manager.db_id, other_manager.db_id)
        self.assertTrue(other_manager.run().success)
        self.assertTrue(self.manager.run().success)

    def test_japan_daily_retention_and_manual_unknown_other_db_protection(self):
        today = datetime(2026, 10, 30, 23, 0, tzinfo=schema.JST)
        with patch("backup._now", return_value=today):
            manual = self.manager.run(manual=True)
        template = manual.path

        def fake_auto(moment, prefix=None):
            path = self.manager.directory / (
                f"inventory-{prefix or self.manager.db_id[:16]}-auto-"
                f"{moment.strftime('%Y%m%dT%H%M%S%f')}-{uuid.uuid4().hex}.sqlite3")
            shutil.copyfile(template, path)  # Only a closed verified backup.
            return path

        for index in range(12):
            fake_auto(today.replace(hour=index))
        for age in range(1, 63):
            fake_auto((today - timedelta(days=age)).replace(hour=8))
            fake_auto((today - timedelta(days=age)).replace(hour=18))
        unknown = self.manager.directory / "my-important.sqlite3"
        unknown.write_bytes(b"unrecognized")
        other_db = fake_auto(today - timedelta(days=100), "f" * 16)
        future = fake_auto(today + timedelta(days=1))
        self.store.receive("A", 0, 1)
        with patch("backup._now", return_value=today):
            result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertFalse(result.skipped)
        self.assertTrue(all(path.exists() for path in (template, unknown, other_db, future)))
        per_day = {}
        for path in self.files():
            match = self.manager._pattern.fullmatch(path.name)
            if match and match[1] == "auto":
                day = datetime.strptime(match[2], "%Y%m%dT%H%M%S%f").date()
                per_day[day] = per_day.get(day, 0) + 1
        self.assertEqual(per_day[today.date()], 10)
        for age in range(1, 61):
            self.assertEqual(per_day[(today - timedelta(days=age)).date()], 1)
        self.assertNotIn((today - timedelta(days=61)).date(), per_day)
        self.assertNotIn((today - timedelta(days=62)).date(), per_day)

    def test_pruning_failure_keeps_new_and_previous_verified_backups(self):
        first = self.manager.run()
        self.store.receive("A", 0, 1)
        with patch.object(self.manager, "_prune", side_effect=PermissionError("cannot prune")):
            second = self.manager.run()
        self.assertTrue(second.success, second.message)
        self.assertIn("世代整理に失敗", second.message)
        self.assertTrue(first.path.exists())
        self.assertTrue(second.path.exists())
        restarted = self.manager_for()
        self.assertIn("世代整理に失敗", restarted.describe_status())
        self.assertIn("cannot prune", restarted.describe_status())
        recovered = restarted.run()
        self.assertTrue(recovered.success, recovered.message)
        self.assertFalse(recovered.skipped)
        self.assertNotIn("世代整理に失敗", restarted.describe_status())

    def test_equal_timestamps_still_keep_exactly_ten_including_newest_publication(self):
        moment = datetime(2026, 10, 30, 23, tzinfo=schema.JST)
        with patch("backup._now", return_value=moment):
            for _ in range(11):
                self.store.receive("A", 0, 1)
                result = self.manager.run()
                self.assertTrue(result.success, result.message)
        self.assertEqual(len(self.files()), 10)
        self.assertTrue(result.path.exists())

    def test_concurrent_duplicate_manager_call_is_rejected(self):
        self.manager._lock.acquire()
        try:
            result = self.manager.run(manual=True)
        finally:
            self.manager._lock.release()
        self.assertFalse(result.success)
        self.assertEqual(result.stage, "busy")
        self.assertEqual(self.files(), [])

    def test_publication_never_overwrites_a_racing_existing_file(self):
        publish = backup._publish_no_replace

        def race(source, destination):
            destination.write_bytes(b"racing file")
            publish(source, destination)

        with patch("backup._publish_no_replace", side_effect=race):
            result = self.manager.run()
        self.assertFalse(result.success)
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(self.files()[0].read_bytes(), b"racing file")
        self.assertFalse(list(self.manager.directory.glob(".pending-*")))

    def test_linked_management_directory_is_refused_without_touching_target(self):
        outside = self.directory / "outside"
        outside.mkdir()
        marker = outside / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        link = self.directory / "linked"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                self.skipTest(f"Windows symlink privilege unavailable (winerror={exc.winerror}): {exc}")
            raise
        manager = self.manager_for(root=link)
        result = manager.run()
        self.assertFalse(result.success)
        self.assertEqual(list(outside.iterdir()), [marker])

    @unittest.skipUnless(os.name == "nt", "Windows junction test")
    def test_junction_management_directory_is_refused_without_touching_target(self):
        import _winapi

        outside = self.directory / "junction target"
        outside.mkdir()
        marker = outside / "keep.txt"
        marker.write_bytes(b"untouched junction target")
        link = self.directory / "junction link"
        _winapi.CreateJunction(str(outside), str(link))
        try:
            self.assertTrue(backup._is_reparse(link.lstat()))
            manager = self.manager_for(root=link)
            self.assertFalse(manager.run().success)
            self.assertEqual(list(outside.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched junction target")
        finally:
            # Remove only the junction itself before TemporaryDirectory cleanup.
            os.rmdir(link)
        self.assertTrue(outside.is_dir())
        self.assertEqual(marker.read_bytes(), b"untouched junction target")

    def test_default_uses_localappdata_outside_checkout_and_sync(self):
        location = self.directory / "isolated-localappdata"
        # Test default path selection without creating an operational directory.
        with patch.dict(os.environ, {"LOCALAPPDATA": str(location)}), \
                patch("backup.__file__", str(self.directory / "different-source" / "backup.py")):
            root = backup.default_backup_root()
        self.assertEqual(root, location / "InventorySalesManagerDemo" / "backups")
        self.assertFalse(location.exists())


if __name__ == "__main__":
    unittest.main()
