import tempfile
import json
from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import patch
import backup
import restore_backup
from inventory import InventoryStore

class BatchBReproduction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1], prefix='.test-batch-b-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'test.sqlite3'
        store = InventoryStore(self.db)
        store.add_product('P', 'test', 6, 1)
        store.receive('P', 1, 2)
        store.close()
        self.manager = backup.BackupManager(self.db, self.root / 'backups', state_root=self.root / 'state')

    def test_newer_manager_success_survives_old_volatile_cache_and_clock_rollback(self):
        import schema
        moment = datetime(2026, 10, 31, tzinfo=schema.JST)
        with patch('backup._now', return_value=moment), patch.object(self.manager, '_save_state', side_effect=OSError('denied')):
            old = self.manager.run()
        self.assertTrue(old.success)
        other = backup.BackupManager(self.db, self.root / 'backups', state_root=self.root / 'state')
        with patch('backup._now', return_value=moment - timedelta(days=1)):
            newer = other.run(manual=True)
        self.assertTrue(newer.success)
        before = json.loads(other.state_path.read_text(encoding='utf-8'))
        again = self.manager.run()
        self.assertTrue(again.success, again.message)
        self.assertTrue(again.skipped)
        self.assertEqual(again.path, newer.path)
        self.assertEqual(again.created_at, newer.created_at)
        after = json.loads(other.state_path.read_text(encoding='utf-8'))
        self.assertEqual(after['last_success'], before['last_success'])
        self.assertGreater(after['revision'], before['revision'])

    def test_mutex_release_warning_keeps_verified_success(self):
        real = backup._DatabaseMutex.close
        def close(mutex):
            real(mutex)
            raise OSError('release notification failure')
        with patch.object(backup._DatabaseMutex, 'close', close):
            result = self.manager.run(manual=True)
        self.assertTrue(result.success, result.message)
        self.assertIn('排他の解放', result.warning)
        self.assertEqual(backup.validate_database(result.path), backup.validate_database(self.db))
        self.assertTrue(self.manager.run().skipped)

    def test_legacy_state_revision_and_unused_external_record_are_preserved(self):
        self.assertTrue(self.manager.run().success)
        value = json.loads(self.manager.state_path.read_text(encoding='utf-8'))
        value.pop('revision', None)
        value['external_success'] = {'path': 'record-only', 'created_at': 'old'}
        self.manager.state_path.write_text(json.dumps(value), encoding='utf-8')
        other = backup.BackupManager(self.db, self.root / 'backups', state_root=self.root / 'state')
        result = other.run()
        self.assertTrue(result.skipped)
        saved = json.loads(other.state_path.read_text(encoding='utf-8'))
        self.assertEqual(saved['external_success'], value['external_success'])
        self.assertEqual(saved['revision'], 1)

    def test_failed_state_save_does_not_advance_durable_revision(self):
        self.assertTrue(self.manager.run().success)
        before = self.manager.state_path.read_bytes()
        revision = self.manager._state['revision']
        with patch('backup.os.replace', side_effect=OSError('denied')):
            result = self.manager.run(manual=True)
        self.assertTrue(result.success)
        self.assertIsNotNone(result.state_error)
        self.assertEqual(self.manager.state_path.read_bytes(), before)
        self.assertEqual(self.manager._state['revision'], revision)
        recovered = self.manager.run()
        self.assertTrue(recovered.skipped)
        self.assertEqual(recovered.path, result.path)
        self.assertEqual(self.manager._state['revision'], revision + 1)

    def test_new_shared_failure_also_invalidates_volatile_success(self):
        with patch.object(self.manager, '_save_state', side_effect=OSError('denied')):
            self.assertTrue(self.manager.run().success)
        other = backup.BackupManager(self.db, self.root / 'backups', state_root=self.root / 'state')
        with patch('backup.copy_snapshot', side_effect=OSError('copy denied')):
            self.assertFalse(other.run().success)
        result = self.manager.run()
        self.assertTrue(result.success)
        self.assertFalse(result.skipped)

    def test_repeated_state_failures_keep_verified_cache_until_shared_update(self):
        with patch.object(self.manager, '_save_state', side_effect=OSError('denied')):
            first = self.manager.run()
            second = self.manager.run()
        self.assertTrue(first.success)
        self.assertTrue(second.success)
        self.assertTrue(second.skipped)
        self.assertEqual(second.path, first.path)
        self.assertFalse(self.manager.state_path.exists())
        other = backup.BackupManager(self.db, self.root / 'backups', state_root=self.root / 'state')
        newer = other.run(manual=True)
        self.assertTrue(newer.success)
        with patch.object(self.manager, '_save_state', side_effect=OSError('still denied')):
            again = self.manager.run()
        self.assertTrue(again.success)
        self.assertEqual(again.path, newer.path)
        self.assertEqual(self.manager._state['last_success'], other._state['last_success'])

    def test_state_and_release_warnings_both_preserve_success(self):
        real = backup._DatabaseMutex.close
        def close(mutex):
            real(mutex)
            raise OSError('release warning')
        with patch.object(self.manager, '_save_state', side_effect=OSError('state warning')), patch.object(backup._DatabaseMutex, 'close', close):
            result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertIn('state warning', result.state_error)
        self.assertIn('release warning', result.warning)
        self.assertEqual(backup.validate_database(result.path), backup.validate_database(self.db))

    def test_state_failure_is_success_and_next_auto_skips(self):
        with patch.object(self.manager, '_save_state', side_effect=OSError('denied')):
            result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertIsNotNone(result.state_error)
        self.assertTrue(result.path.is_file())
        self.assertEqual(backup.validate_database(result.path), backup.validate_database(self.db))
        again = self.manager.run()
        self.assertTrue(again.skipped, again.message)
        self.assertEqual(again.path, result.path)

    def test_restore_cleanup_failure_keeps_success(self):
        result = self.manager.run()
        target = self.root / 'restored.sqlite3'
        real = restore_backup.tempfile.TemporaryDirectory.cleanup
        def cleanup(obj):
            real(obj)
            raise OSError('cleanup denied')
        with patch.object(restore_backup.tempfile.TemporaryDirectory, 'cleanup', cleanup):
            self.assertEqual(restore_backup.main(['--source', str(result.path), '--target', str(target)]), 0)
        self.assertEqual(backup.validate_database(target), backup.validate_database(self.db))

    def test_old_cli_option_refused_before_database(self):
        import app
        from contextlib import redirect_stderr
        import io
        for args in (['--secondary-backup-dir'], ['--secondary-backup-dir', 'relative'], ['--secondary-backup-dir=']):
            output = io.StringIO()
            with patch('app.InventoryStore') as store, redirect_stderr(output):
                self.assertEqual(app.main(['--db-kind', 'production', *args]), 2)
            store.assert_not_called()
            self.assertIn('廃止', output.getvalue())

    def test_restore_original_error_survives_cleanup_error(self):
        result = self.manager.run()
        target = self.root / 'restored.sqlite3'
        real = restore_backup.tempfile.TemporaryDirectory.cleanup
        def cleanup(obj):
            real(obj)
            raise OSError('cleanup failure')
        with patch.object(restore_backup.tempfile.TemporaryDirectory, 'cleanup', cleanup), patch('backup.copy_snapshot', side_effect=ValueError('original failure')):
            with self.assertRaisesRegex(ValueError, 'original failure'):
                restore_backup.restore_database(result.path, target)
        self.assertFalse(target.exists())

    def test_status_time_reassessment_has_no_io(self):
        from datetime import timedelta
        result = self.manager.run()
        moment = backup._now()
        with patch('backup._now', return_value=moment + timedelta(days=3)), patch.object(Path, 'lstat', side_effect=AssertionError('filesystem probe')), patch('schema._connect', side_effect=AssertionError('DB probe')):
            self.assertIn('3日', self.manager.describe_status(check_files=False))
