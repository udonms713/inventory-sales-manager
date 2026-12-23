"""Process exclusion uses only new test DBs and children created by this suite."""

from datetime import timedelta
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup
from inventory import InventoryStore


WORKSPACE = Path(__file__).resolve().parents[1]
CHILD = r'''
from pathlib import Path
import sys
from unittest.mock import patch
import backup
db, root, state, ready = map(Path, sys.argv[1:])
original = backup.copy_snapshot
def pause(*args, **kwargs):
    ready.write_text('ready')
    sys.stdin.readline()
    return original(*args, **kwargs)
with patch('backup.copy_snapshot', side_effect=pause):
    result = backup.BackupManager(db, root, state_root=state).run(manual=True)
assert result.success, result
'''


@unittest.skipUnless(os.name == 'nt', 'Windows named mutex tests')
class BackupMutexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='.test-mutex-', dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / 'source.sqlite3'
        store = InventoryStore(self.database)
        store.add_product('A', '試験用', 1, 0)
        store.close()
        self.root = self.directory / 'backups'
        self.state_root = self.directory / 'state'
        self.manager = self.manager_for()

    def manager_for(self, database=None):
        return backup.BackupManager(database or self.database, self.root,
                                    state_root=self.state_root)

    def tree(self):
        return {str(p.relative_to(self.directory)): p.read_bytes()
                for root in (self.root, self.state_root)
                for p in root.rglob('*') if p.is_file()}

    def child(self, script=CHILD):
        ready = self.directory / 'child-ready'
        process = subprocess.Popen(
            [sys.executable, '-B', '-u', '-c', script, str(self.database),
             str(self.root), str(self.state_root), str(ready)],
            cwd=WORKSPACE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        def cleanup():
            if process.poll() is None:
                process.kill()  # Only this test's newly created child.
            process.communicate(timeout=10)
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 10
        while not ready.exists():
            if process.poll() is not None or time.monotonic() > deadline:
                self.fail('test child did not become ready: ' + str(process.poll()))
            time.sleep(0.01)
        return process

    def test_separate_managers_same_thread_cannot_reenter_mutex(self):
        other = self.manager_for()
        original = backup.copy_snapshot
        observed = []
        def overlap(*args, **kwargs):
            with patch('backup.copy_snapshot', wraps=original):
                observed.append(other.run(manual=True))
            return original(*args, **kwargs)
        with patch('backup.copy_snapshot', side_effect=overlap):
            result = self.manager.run(manual=True)
        self.assertTrue(result.success, result.message)
        self.assertFalse(observed[0].success)
        self.assertEqual(observed[0].stage, 'busy')
        self.assertFalse(observed[0].skipped)
        self.assertEqual(len(list(self.root.rglob('*.sqlite3'))), 1)
        self.assertTrue(other.run(manual=True).success)

    def test_other_process_busy_changes_nothing_and_preserves_three_day_warning(self):
        moment = backup._now() - timedelta(days=4)
        with patch('backup._now', return_value=moment):
            self.assertTrue(self.manager.run().success)
        child = self.child()
        before = self.tree()
        source = self.database.read_bytes()
        with patch('schema._connect', side_effect=AssertionError('busy must not connect')):
            result = self.manager.run()
        self.assertFalse(result.success)
        self.assertEqual(result.stage, 'busy')
        self.assertFalse(result.skipped)
        self.assertIn('別のアプリ', result.message)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.database.read_bytes(), source)
        status = self.manager.describe_status()
        self.assertIn('未実施', status)
        self.assertIn('3日以上', status)
        out, err = child.communicate('\n', timeout=10)
        self.assertEqual(child.returncode, 0, out + err)
        self.assertTrue(self.manager.run(manual=True).success)

    def test_state_is_reloaded_after_lock_even_if_cached_state_had_warning(self):
        stale = self.manager_for()
        stale._state_warning = 'old read failure'
        first = self.manager.run()
        self.assertTrue(first.success)
        result = stale.run()
        self.assertTrue(result.success, result.message)
        self.assertTrue(result.skipped)
        self.assertEqual(result.path, first.path)

    def test_different_databases_are_independent(self):
        other_path = self.directory / 'other.sqlite3'
        store = InventoryStore(other_path)
        store.close()
        other = self.manager_for(other_path)
        child = self.child()
        result = other.run()
        self.assertTrue(result.success, result.message)
        out, err = child.communicate('\n', timeout=10)
        self.assertEqual(child.returncode, 0, out + err)

    def test_stale_manager_uses_other_process_success_without_overwriting_it(self):
        stale = self.manager_for()
        child = self.child()
        out, err = child.communicate('\n', timeout=10)
        self.assertEqual(child.returncode, 0, out + err)
        fresh = self.manager_for()
        result = stale.run()
        self.assertTrue(result.success, result.message)
        self.assertTrue(result.skipped)
        self.assertEqual(result.path, Path(fresh._state['last_success']['path']))
        self.assertEqual(len(list(self.root.rglob('*.sqlite3'))), 1)

    def test_mutex_remains_owned_through_state_publication(self):
        original = self.manager._save_state
        other = self.manager_for()
        results = []
        def saving():
            results.append(other.run())
            return original()
        with patch.object(self.manager, '_save_state', side_effect=saving):
            self.assertTrue(self.manager.run().success)
        self.assertFalse(results[0].success)
        self.assertEqual(results[0].stage, 'busy')

    def test_crashed_child_mutex_forces_new_validation_and_skips_pruning(self):
        first = self.manager.run()
        self.assertTrue(first.success)
        holder = r'''
from pathlib import Path
import sys
import backup
mutex = backup._DatabaseMutex(backup.database_identifier(sys.argv[1]))
assert mutex.acquire()
Path(sys.argv[4]).write_text('ready')
sys.stdin.readline()
'''
        child = self.child(holder)
        # Keep a second handle open so the named object survives child death.
        retained = backup._DatabaseMutex(self.manager.db_id)
        self.addCleanup(retained.close)
        child.kill()  # Only this test's deliberately created holder.
        child.communicate(timeout=10)
        with patch.object(self.manager, '_prune', side_effect=AssertionError('abandoned prune')), \
                patch('backup.validate_database', wraps=backup.validate_database) as validate:
            recovered = self.manager.run()
        self.assertTrue(recovered.success, recovered.message)
        self.assertFalse(recovered.skipped)
        self.assertNotEqual(recovered.path, first.path)
        validate.assert_called_once()
        self.assertIn('異常終了', recovered.message)
        self.assertIn('見送り', recovered.message)
        self.assertTrue(first.path.exists())
        next_run = self.manager.run()
        self.assertTrue(next_run.success)
        self.assertFalse(next_run.skipped)  # Clear the deferred cleanup warning.

    def test_native_create_and_wait_failures_never_write_shared_state(self):
        self.assertTrue(self.manager.run().success)
        before = self.tree()
        for phase in ('create', 'wait'):
            with self.subTest(phase=phase):
                calls = []
                api = SimpleNamespace(
                    CreateMutexW=lambda *_: 0 if phase == 'create' else 2**40,
                    WaitForSingleObject=lambda *_: 0xFFFFFFFF,
                    ReleaseMutex=lambda *_: self.fail('unowned release'),
                    CloseHandle=lambda handle: calls.append(handle) or 1)
                ctypes.set_last_error(5)
                with patch('backup._mutex_api', return_value=api):
                    result = self.manager.run()
                self.assertFalse(result.success)
                self.assertEqual(result.stage, 'mutex')
                self.assertIn('排他を取得できません', result.message)
                self.assertIn('5', result.message)
                self.assertEqual(self.tree(), before)
                self.assertEqual(calls, [] if phase == 'create' else [2**40])
        self.assertTrue(self.manager.run().success)

    def test_native_timeout_does_not_release_unowned_mutex(self):
        api = SimpleNamespace(CreateMutexW=lambda *_: 2**40,
                              WaitForSingleObject=lambda *_: 0x102,
                              ReleaseMutex=lambda *_: self.fail('unowned release'),
                              CloseHandle=lambda *_: 1)
        with patch('backup._mutex_api', return_value=api):
            result = self.manager.run()
        self.assertFalse(result.success)
        self.assertEqual(result.stage, 'busy')
        self.assertEqual(self.tree(), {})

    def test_native_handle_prototypes_and_full_identifier(self):
        api = backup._mutex_api()
        self.assertEqual(api.CreateMutexW.restype, ctypes.wintypes.HANDLE)
        self.assertEqual(api.WaitForSingleObject.argtypes[0], ctypes.wintypes.HANDLE)
        calls = []
        fake = SimpleNamespace(CreateMutexW=lambda *args: calls.append(args) or 2**40,
                               WaitForSingleObject=lambda *_: 0,
                               ReleaseMutex=lambda *_: 1, CloseHandle=lambda *_: 1)
        with patch('backup._mutex_api', return_value=fake):
            mutex = backup._DatabaseMutex(self.manager.db_id)
            self.assertTrue(mutex.acquire())
            mutex.close()
        self.assertEqual(calls[0][2], 'Global\\InventorySalesManagerDemo.Backup.' + self.manager.db_id)

    def test_exception_releases_mutex_for_next_manager(self):
        with patch('backup.copy_snapshot', side_effect=OSError('injected copy failure')):
            self.assertFalse(self.manager.run().success)
        self.assertTrue(self.manager_for().run().success)

    def test_other_thread_cannot_release_owner_or_run_same_database(self):
        mutex = backup._DatabaseMutex(self.manager.db_id)
        self.assertTrue(mutex.acquire())
        try:
            observed = []
            def other_thread():
                try:
                    mutex.close()
                except RuntimeError:
                    observed.append('wrong owner refused')
                observed.append(self.manager_for().run())
            worker = threading.Thread(target=other_thread)
            worker.start()
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
            self.assertEqual(observed[0], 'wrong owner refused')
            self.assertFalse(observed[1].success)
            self.assertEqual(self.tree(), {})
        finally:
            mutex.close()
        self.assertTrue(self.manager.run().success)

    def test_missing_shared_state_is_not_replaced_with_old_cache(self):
        self.assertTrue(self.manager.run().success)
        self.manager.state_path.unlink()
        result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertFalse(result.skipped)

    def test_native_release_and_close_failures_are_reported_without_gui_exception(self):
        for phase in ('release', 'close'):
            with self.subTest(phase=phase):
                api = SimpleNamespace(CreateMutexW=lambda *_: 2**40,
                                      WaitForSingleObject=lambda *_: 0,
                                      ReleaseMutex=lambda *_: 0 if phase == 'release' else 1,
                                      CloseHandle=lambda *_: 0 if phase == 'close' else 1)
                ctypes.set_last_error(5)
                with patch('backup._mutex_api', return_value=api), \
                        patch.object(backup._DatabaseMutex, '_held', set()):
                    result = self.manager.run(manual=True)
                    if phase == 'release':
                        retry = self.manager_for().run()
                        self.assertFalse(retry.success)
                        self.assertEqual(retry.stage, 'busy')
                self.assertTrue(result.success, result.message)
                self.assertIn('排他の解放', result.warning)
                self.assertEqual(backup.validate_database(result.path), backup.validate_database(self.database))


if __name__ == '__main__':
    unittest.main()
