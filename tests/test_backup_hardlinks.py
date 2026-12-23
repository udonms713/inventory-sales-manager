"""Source aliases use only temporary SQLite databases and this suite's children."""

from datetime import timedelta
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup
from inventory import InventoryStore


WORKSPACE = Path(__file__).resolve().parents[1]
CHILD = r'''
import json
from pathlib import Path
import sys
import backup
db, root, state, ready = map(Path, sys.argv[1:])
manager = backup.BackupManager(db, root, state_root=state)
ready.write_text('ready')
sys.stdin.readline()
result = manager.run(manual=True)
print(json.dumps({'success': result.success, 'skipped': result.skipped,
                  'message': result.message}))
'''


@unittest.skipUnless(os.name == "nt", "Windows source hard-link tests")
class BackupHardlinkTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-hardlinks-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "source.sqlite3"
        store = InventoryStore(self.database)
        store.add_product("A", "ハードリンク試験用", 1, 0)
        store.close()
        self.root = self.directory / "backups"
        self.state_root = self.directory / "state"

    def manager_for(self, database=None):
        return backup.BackupManager(database or self.database, self.root,
                                    state_root=self.state_root)

    def management_tree(self):
        return {str(path.relative_to(self.directory)):
                None if path.is_dir() else path.read_bytes()
                for root in (self.root, self.state_root) if root.exists()
                for path in (root, *root.rglob("*"))}

    def assert_not_performed(self, result):
        self.assertFalse(result.success, result)
        self.assertEqual(result.stage, "source")
        self.assertFalse(result.skipped)
        self.assertIsNone(result.path)
        self.assertIn("未実施", result.message)

    def hard_link(self):
        alias = self.directory / "source alias.sqlite3"
        os.link(self.database, alias)
        self.assertTrue(os.path.samefile(self.database, alias))
        self.assertEqual(self.database.stat().st_nlink, 2)
        self.assertEqual(alias.stat().st_nlink, 2)
        return alias

    def test_single_link_database_still_creates_verified_backup(self):
        self.assertEqual(self.database.stat().st_nlink, 1)
        before = self.database.read_bytes()
        result = self.manager_for().run()
        self.assertTrue(result.success, result.message)
        self.assertFalse(result.skipped)
        self.assertEqual(backup.validate_database(result.path),
                         backup.validate_database(self.database))
        self.assertEqual(self.database.read_bytes(), before)

    def test_both_source_names_are_refused_when_database_has_hard_link(self):
        alias = self.hard_link()
        before = self.database.read_bytes()
        for path in (self.database, alias):
            with self.subTest(path=path.name):
                manager = self.manager_for(path)
                with patch("schema._connect", side_effect=AssertionError("refused source must not connect")):
                    result = manager.run(manual=True)
                self.assert_not_performed(result)
                self.assertIn("未実施", manager.describe_status())
                self.assertEqual(self.management_tree(), {})
                self.assertEqual(self.database.read_bytes(), before)
                self.assertEqual(alias.read_bytes(), before)

    def test_refusal_preserves_existing_backup_and_shared_state(self):
        manager = self.manager_for()
        self.assertTrue(manager.run().success)
        alias = self.hard_link()
        before = self.management_tree()
        source = self.database.read_bytes()
        for path in (self.database, alias):
            with self.subTest(path=path.name):
                other = self.manager_for(path)
                with patch("schema._connect", side_effect=AssertionError("refused source must not connect")), \
                        patch.object(other, "_prune", side_effect=AssertionError("refused source must not prune")), \
                        patch.object(other, "_save_state", side_effect=AssertionError("refused source must not save")):
                    self.assert_not_performed(other.run())
                self.assertEqual(self.management_tree(), before)
                self.assertEqual(self.database.read_bytes(), source)

    def test_removing_alias_allows_same_manager_to_recover(self):
        manager = self.manager_for()
        identifier = manager.db_id
        alias = self.hard_link()
        self.assert_not_performed(manager.run())
        alias.unlink()
        self.assertEqual(self.database.stat().st_nlink, 1)
        result = manager.run()
        self.assertTrue(result.success, result.message)
        self.assertFalse(result.skipped)
        self.assertEqual(manager.db_id, identifier)
        self.assertNotIn("未実施", manager.describe_status())

    def test_unknown_or_invalid_link_count_fails_closed_without_shared_changes(self):
        manager = self.manager_for()
        self.assertTrue(manager.run().success)
        before = self.management_tree()
        source = self.database.read_bytes()
        original_stat = Path.stat
        for condition in ("oserror", "missing", None, 0, -1, 2, 1.0, True):
            with self.subTest(condition=condition):
                def stat_with_unknown_links(path, *args, **kwargs):
                    info = original_stat(path, *args, **kwargs)
                    if path != self.database:
                        return info
                    if condition == "oserror":
                        raise PermissionError("injected source stat failure")
                    values = {name: getattr(info, name) for name in
                              ("st_mode", "st_dev", "st_ino")}
                    if condition != "missing":
                        values["st_nlink"] = condition
                    return SimpleNamespace(**values)
                with patch.object(Path, "stat", new=stat_with_unknown_links), \
                        patch("schema._connect", side_effect=AssertionError("unknown source must not connect")), \
                        patch.object(manager, "_save_state", side_effect=AssertionError("unknown source must not save")):
                    self.assert_not_performed(manager.run())
                self.assertEqual(self.management_tree(), before)
                self.assertEqual(self.database.read_bytes(), source)
        self.assertTrue(manager.run().success)

    def test_link_added_after_mutex_acquisition_is_refused_before_shared_io(self):
        manager = self.manager_for()
        alias = self.directory / "added after acquire.sqlite3"
        original_acquire = backup._DatabaseMutex.acquire
        before = self.database.read_bytes()
        def acquire_then_link(mutex):
            acquired = original_acquire(mutex)
            if acquired:
                os.link(self.database, alias)
            return acquired
        with patch.object(backup._DatabaseMutex, "acquire", new=acquire_then_link), \
                patch("schema._connect", side_effect=AssertionError("changed source must not connect")), \
                patch.object(manager, "_load_state", side_effect=AssertionError("changed source must not reload state")), \
                patch.object(manager, "_save_state", side_effect=AssertionError("changed source must not save")):
            self.assert_not_performed(manager.run())
        self.assertTrue(os.path.samefile(self.database, alias))
        self.assertEqual(self.management_tree(), {})
        self.assertEqual(self.database.read_bytes(), before)
        alias.unlink()
        self.assertTrue(manager.run().success)

    def test_stat_error_after_mutex_acquisition_is_refused_before_shared_io(self):
        manager = self.manager_for()
        original_acquire = backup._DatabaseMutex.acquire
        original_stat = Path.stat
        acquired = False
        def acquire_then_invalidate(mutex):
            nonlocal acquired
            acquired = original_acquire(mutex)
            return acquired
        def failing_source_stat(path, *args, **kwargs):
            if acquired and path == self.database:
                raise PermissionError("injected post-acquisition source stat failure")
            return original_stat(path, *args, **kwargs)
        with patch.object(backup._DatabaseMutex, "acquire", new=acquire_then_invalidate), \
                patch.object(Path, "stat", new=failing_source_stat), \
                patch("schema._connect", side_effect=AssertionError("unknown source must not connect")), \
                patch.object(manager, "_load_state", side_effect=AssertionError("unknown source must not reload state")), \
                patch.object(manager, "_save_state", side_effect=AssertionError("unknown source must not save")):
            self.assert_not_performed(manager.run())
        self.assertTrue(acquired)
        self.assertEqual(self.management_tree(), {})
        self.assertTrue(manager.run().success)

    def test_link_added_during_snapshot_is_refused_before_backup_or_state_changes(self):
        manager = self.manager_for()
        alias = self.directory / "added during snapshot.sqlite3"
        original_snapshot = backup.snapshot_connection
        before = self.database.read_bytes()
        def snapshot_then_link(connection):
            result = original_snapshot(connection)
            os.link(self.database, alias)
            return result
        with patch("backup.snapshot_connection", side_effect=snapshot_then_link), \
                patch("backup.copy_snapshot", side_effect=AssertionError("changed source must not copy")), \
                patch.object(manager, "_prune", side_effect=AssertionError("changed source must not prune")), \
                patch.object(manager, "_save_state", side_effect=AssertionError("changed source must not save")):
            self.assert_not_performed(manager.run())
        self.assertTrue(os.path.samefile(self.database, alias))
        self.assertEqual(self.management_tree(), {})
        self.assertEqual(self.database.read_bytes(), before)
        alias.unlink()
        self.assertTrue(manager.run().success)

    def test_database_replaced_after_mutex_acquisition_is_refused_before_shared_io(self):
        manager = self.manager_for()
        replacement = self.directory / "replacement.sqlite3"
        store = InventoryStore(replacement)
        store.add_product("B", "置換元の試験DB", 1, 0)
        store.close()
        expected = replacement.read_bytes()
        original_acquire = backup._DatabaseMutex.acquire
        def acquire_then_replace(mutex):
            acquired = original_acquire(mutex)
            if acquired:
                os.replace(replacement, self.database)
            return acquired
        with patch.object(backup._DatabaseMutex, "acquire", new=acquire_then_replace), \
                patch("schema._connect", side_effect=AssertionError("replaced source must not connect")), \
                patch.object(manager, "_load_state", side_effect=AssertionError("replaced source must not reload state")), \
                patch.object(manager, "_save_state", side_effect=AssertionError("replaced source must not save")):
            self.assert_not_performed(manager.run())
        self.assertEqual(self.management_tree(), {})
        self.assertEqual(self.database.read_bytes(), expected)
        self.assertTrue(manager.run().success)

    def test_two_processes_refuse_both_aliases_without_creating_management_files(self):
        import json

        alias = self.hard_link()
        before = self.database.read_bytes()
        children = []
        for index, path in enumerate((self.database, alias)):
            ready = self.directory / ("ready-" + str(index))
            child = subprocess.Popen(
                [sys.executable, "-B", "-u", "-c", CHILD, str(path),
                 str(self.root), str(self.state_root), str(ready)],
                cwd=WORKSPACE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)
            children.append((child, ready))
            def cleanup(process=child):
                if process.poll() is None:
                    process.kill()  # Only this test's newly created child.
                process.communicate(timeout=10)
            self.addCleanup(cleanup)
        deadline = time.monotonic() + 10
        while not all(ready.exists() for _, ready in children):
            if any(child.poll() is not None for child, _ in children) or time.monotonic() > deadline:
                self.fail("new test children did not become ready")
            time.sleep(0.01)
        # Both processes have reached the same start gate before either runs.
        for child, _ in children:
            child.stdin.write("run\n")
            child.stdin.flush()
        for child, _ in children:
            output, error = child.communicate(timeout=10)
            self.assertEqual(child.returncode, 0, output + error)
            result = json.loads(output)
            self.assertFalse(result["success"])
            self.assertFalse(result["skipped"])
            self.assertIn("未実施", result["message"])
        self.assertEqual(self.management_tree(), {})
        self.assertEqual(self.database.read_bytes(), before)

    def test_real_manager_refusal_notifies_all_gui_triggers_and_preserves_old_success_warning(self):
        import tkinter as tk
        from app import InventoryApp

        manager = self.manager_for()
        old = backup._now() - timedelta(days=4)
        with patch("backup._now", return_value=old):
            self.assertTrue(manager.run().success)
        self.hard_link()
        before = self.management_tree()
        source = self.database.read_bytes()
        store = InventoryStore(self.database)
        self.addCleanup(store.close)
        with patch("app.messagebox.showwarning") as warning, \
                patch("app.messagebox.showerror") as error, \
                patch("app.messagebox.showinfo") as information, \
                patch.object(manager, "run", wraps=manager.run) as run:
            app = InventoryApp(store, backup_manager=manager)
            def cleanup_app():
                try:
                    app.destroy()
                except tk.TclError:
                    pass
            self.addCleanup(cleanup_app)
            app.update_idletasks()
            app.update()
            app.withdraw()
            run.assert_called_once_with(manual=False, trigger="startup")
            warning.assert_called_once()
            self.assertIn("未実施", warning.call_args.args[1])
            self.assertIn("3日以上", app.backup_status_var.get())
            error.assert_not_called()
            information.assert_not_called()
            app.manual_backup()
            run.assert_called_with(manual=True, trigger="manual")
            error.assert_called_once()
            self.assertIn("未実施", error.call_args.args[1])
            self.assertIn("3日以上", app.backup_status_var.get())
            information.assert_not_called()
            with patch.object(app, "_ask_shutdown_retry", return_value=False) as retry:
                app.request_close()
            run.assert_called_with(manual=False, trigger="shutdown")
            retry.assert_called_once()
            self.assertIn("未実施", retry.call_args.args[0])
        self.assertEqual(self.management_tree(), before)
        self.assertEqual(self.database.read_bytes(), source)
        self.assertIn("3日以上", manager.describe_status())


if __name__ == "__main__":
    unittest.main()
