"""PC内バックアップの状態更新と終了時警告を実Tkで確認する。"""
from datetime import timedelta
from pathlib import Path
import unittest
from unittest.mock import patch

import backup
from tests import test_backup_gui


class BatchBGuiTests(unittest.TestCase):
    setUp = test_backup_gui.BackupGuiTests.setUp
    destroy_app = test_backup_gui.BackupGuiTests.destroy_app
    pump = test_backup_gui.BackupGuiTests.pump

    def test_status_timer_single_registration_and_destroy_cancellation(self):
        identifier = self.app._backup_status_timer
        self.app._schedule_backup_status()
        self.assertEqual(self.app._backup_status_timer, identifier)
        self.assertIn(identifier, self.app.tk.call('after', 'info'))
        self.app.destroy()
        self.assertNotIn(identifier, self.app.tk.call('after', 'info'))

    def test_three_day_status_updates_without_run_or_io(self):
        moment = backup._now()
        self.run.reset_mock()
        self.app.after_cancel(self.app._backup_status_timer)
        with patch('backup._now', return_value=moment + timedelta(days=3)), patch.object(Path, 'lstat', side_effect=AssertionError('probe')):
            self.app._tick_backup_status()
        self.assertIn('3日', self.app.backup_status_var.get())
        self.run.assert_not_called()

    def test_state_warning_does_not_offer_shutdown_retry(self):
        with patch.object(self.manager, '_save_state', side_effect=OSError('denied')), patch.object(self.app, '_ask_shutdown_retry') as retry:
            self.store.receive('P', 0, 1)
            self.app.request_close()
        retry.assert_not_called()
        self.assertIn('状態記録警告', self.showwarning.call_args.args[0])

    def test_external_controls_and_process_state_are_absent(self):
        for name in ('external_button', 'defer_external_button', 'external_status_var',
                     'external_backup', 'defer_external_backup', '_external_process', '_poll_external'):
            self.assertFalse(hasattr(type(self.app), name) or name in self.app.__dict__, name)
        def texts(widget):
            values = [str(widget.cget('text'))] if 'text' in widget.keys() else []
            for child in widget.winfo_children():
                values.extend(texts(child))
            return values
        self.assertFalse(any('外部' in value or value == '後で' for value in texts(self.app)))

    def test_manual_release_warning_is_shown_with_verified_path(self):
        real = backup._DatabaseMutex.close
        def close(mutex):
            real(mutex)
            raise OSError('release warning')
        with patch.object(backup._DatabaseMutex, 'close', close):
            self.app.manual_backup()
        text = self.showwarning.call_args.args[1]
        self.assertIn('release warning', text)
        self.assertIn(str(self.manager._state['last_success']['path']), text)
        self.showerror.assert_not_called()
        self.showinfo.assert_not_called()
        self.assertFalse(self.app._backup_active)

    def test_shutdown_release_warning_does_not_retry_verified_backup(self):
        real = backup._DatabaseMutex.close
        def close(mutex):
            real(mutex)
            raise OSError('release warning')
        with patch.object(backup._DatabaseMutex, 'close', close), patch.object(self.app, '_ask_shutdown_retry') as retry:
            self.app.request_close()
        retry.assert_not_called()
        self.assertIn('release warning', self.showwarning.call_args.args[1])
