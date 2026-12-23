"""CSV dialogs and operation exclusion with real Tk and new temporary databases."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from app import InventoryApp
from inventory import InventoryStore
from tests.test_csv_import import HEADER


WORKSPACE = Path(__file__).resolve().parents[1]


class CsvGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='.test-csv-gui-', dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / 'new.sqlite3'
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product('OLD', '既存', 6, 1)
        self.store.receive('OLD', 0, 10)
        self.path = self.directory / 'input.csv'
        self.path.write_bytes((HEADER + '0001,ノート,12,6,24\n0002,鉛筆,6,3,0\n').encode('utf-8'))
        for name in ('showerror', 'showinfo', 'showwarning', 'askyesno'):
            popup = patch(f'app.messagebox.{name}')
            setattr(self, name, popup.start())
            self.addCleanup(popup.stop)
        self.askyesno.return_value = True
        select = patch('app.filedialog.askopenfilename', return_value=str(self.path))
        self.select = select.start()
        self.addCleanup(select.stop)
        save = patch('app.filedialog.asksaveasfilename', return_value=str(self.directory / 'template.csv'))
        self.save = save.start()
        self.addCleanup(save.stop)
        try:
            self.app = InventoryApp(self.store)
        except tk.TclError as exc:
            if 'no display name' in str(exc).lower() or 'connect to display' in str(exc).lower():
                self.skipTest(f'Tk display unavailable: {exc}')
            raise
        self.addCleanup(self.app.destroy)
        self.app.withdraw()
        self.app.refresh_products(preferred_code='OLD')
        self.pump()

    def pump(self):
        self.app.update_idletasks()
        self.app.update()

    def snapshot(self):
        return tuple(tuple(tuple(r) for r in self.store._connection.execute(f'SELECT * FROM {table} ORDER BY 1'))
                     for table in ('products', 'product_revisions', 'stock_movements'))

    def test_heading_button_groups_fit_two_rows_without_overlap_or_moving_lower_areas(self):
        self.app.deiconify()
        heading = self.app.csv_import_button.master
        buttons = sorted((widget for widget in heading.winfo_children()
                          if widget.winfo_class() == 'TButton'),
                         key=lambda widget: (int(widget.grid_info()['row']), int(widget.grid_info()['column'])))
        self.assertEqual([button.cget('text') for button in buttons],
                         ['商品マスタ変更履歴', '在庫変動履歴', '＋ 新規商品',
                          'バックアップ作成', 'CSV取込', 'CSVひな形を保存'])
        for width, height in ((1060, 730), (940, 690), (1280, 800)):
            with self.subTest(size=(width, height)):
                self.app.geometry(f'{width}x{height}')
                self.pump()
                self.assertEqual(len({button.winfo_y() for button in buttons}), 2)
                for row in (0, 1):
                    group = [button for button in buttons if button.grid_info()['row'] == row]
                    self.assertEqual(len(group), 3)
                    for left, right in zip(group, group[1:]):
                        self.assertLess(left.winfo_x() + left.winfo_width(), right.winfo_x())
                for button in buttons:
                    self.assertGreaterEqual(button.winfo_x(), 0)
                    self.assertLessEqual(button.winfo_x() + button.winfo_width(), heading.winfo_width())
                    self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                title = next(widget for widget in heading.winfo_children() if widget.winfo_class() == 'TLabel')
                self.assertLess(title.winfo_x() + title.winfo_width(), buttons[0].winfo_x())

                # The backup button keeps the second row stable even while CSV
                # controls are hidden; work areas must not shift or shrink.
                areas = (self.app.search_entry, self.app.tree, self.app.code_entry,
                         self.app.receive_button, self.app.ship_button)
                def positions():
                    return [(widget.winfo_rooty(), widget.winfo_height()) for widget in areas]
                with_csv = positions()
                heading_height = heading.winfo_height()
                for button in (self.app.csv_import_button, self.app.csv_template_button):
                    button.grid_remove()
                self.pump()
                self.assertEqual(heading.winfo_height(), heading_height)
                self.assertEqual(positions(), with_csv)
                for button in (self.app.csv_import_button, self.app.csv_template_button):
                    button.grid()
                self.pump()

    def test_selection_cancel_does_not_confirm_or_write(self):
        before = self.snapshot()
        self.select.return_value = ''
        self.app.csv_import_button.invoke()
        self.assertEqual(self.snapshot(), before)
        self.askyesno.assert_not_called()
        self.assertFalse(self.app._stock_operation_active)

    def test_confirmation_cancel_defaults_no_and_displays_totals(self):
        before = self.snapshot()
        self.askyesno.return_value = False
        self.app.import_csv()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.askyesno.call_args.kwargs['default'], 'no')
        self.assertIn('2件', self.askyesno.call_args.args[1])
        self.assertIn('24個', self.askyesno.call_args.args[1])
        self.showinfo.assert_not_called()

    def test_import_button_registers_refreshes_main_and_open_histories(self):
        history = self.app.open_history('stock')
        master = self.app.open_history('product')
        self.app.csv_import_button.invoke()
        self.assertEqual(self.app.tree.set('0001', 'stock'), '24')
        self.assertEqual(self.app.tree.set('0002', 'stock'), '0')
        self.assertEqual(len(history.tree.get_children()), 3)
        self.assertEqual(len(master.tree.get_children()), 3)
        self.assertEqual(self.store.get_product('OLD').stock, 10)
        self.assertIn('2件', self.showinfo.call_args.args[1])
        self.assertFalse(self.app._csv_active)
        self.assertFalse(self.app.csv_import_button.instate(['disabled']))

    def test_invalid_csv_does_not_confirm_and_reports_line_and_column(self):
        before = self.snapshot()
        self.path.write_bytes((HEADER + 'GOOD,正常,1,0,1\nBAD,不正,0,0,1\n').encode('utf-8'))
        self.app.import_csv()
        self.assertEqual(self.snapshot(), before)
        self.askyesno.assert_not_called()
        self.assertIn('3行目・ケース入数', self.showerror.call_args.args[1])
        self.showinfo.assert_not_called()

    def test_repeat_rejects_before_confirmation(self):
        self.app.import_csv()
        before = self.snapshot()
        self.askyesno.reset_mock()
        self.showinfo.reset_mock()
        self.app.import_csv()
        self.assertEqual(self.snapshot(), before)
        self.askyesno.assert_not_called()
        self.showinfo.assert_not_called()
        self.assertIn('重複', self.showerror.call_args.args[1])

    def test_duplicate_added_during_confirmation_rolls_back_all(self):
        def confirm(*args, **kwargs):
            other = InventoryStore(self.database)
            try:
                other.add_product('0002', '別接続', 1, 0)
            finally:
                other.close()
            return True
        self.askyesno.side_effect = confirm
        self.app.import_csv()
        self.assertEqual([p.code for p in self.store.list_products()], ['0002', 'OLD'])
        self.showinfo.assert_not_called()
        self.assertIn('3行目・商品コード', self.showerror.call_args.args[1])

    def test_import_date_is_sampled_after_confirmation(self):
        before = datetime(2026, 11, 2, 14, 59, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 2, 15, 0, 1, tzinfo=timezone.utc)
        with patch('schema.datetime') as clock:
            clock.now.return_value = before
            def confirm(*args, **kwargs):
                clock.now.assert_not_called()
                clock.now.return_value = after
                return True
            self.askyesno.side_effect = confirm
            self.app.import_csv()
            self.assertEqual(clock.now.call_count, 1)
        self.assertEqual(self.store.list_product_history('0001').items[0].business_date, '2026-11-03')

    def test_confirmation_blocks_all_background_writes_and_reentry(self):
        history = self.app.open_history('stock')
        history.tree.selection_set(str(self.store.list_stock_history().items[0].id))
        adjustment = self.app.open_adjustment()
        adjustment.quantity_var.set('1')
        adjustment.reason_var.set('その他')
        before = self.snapshot()
        def confirm(*args, **kwargs):
            self.app.import_csv()
            self.app.save_csv_template()
            self.app.save_product()
            self.app.receive_stock()
            self.app.ship_stock()
            history.cancel_selected()
            adjustment.save_adjustment()
            self.app.manual_backup()
            self.app.request_close()
            self.assertIsNone(self.app.open_history('product'))
            self.assertEqual(self.snapshot(), before)
            self.assertTrue(self.app.csv_import_button.instate(['disabled']))
            self.assertTrue(self.app.csv_template_button.instate(['disabled']))
            return True
        self.askyesno.side_effect = confirm
        self.app.import_csv()
        self.select.assert_called_once()
        self.save.assert_not_called()
        self.askyesno.assert_called_once()
        self.assertEqual(self.store.get_product('OLD').stock, 10)

    def test_reentry_during_write_and_success_is_ignored(self):
        original = self.store.import_products
        def importing(rows):
            self.app.import_csv()
            return original(rows)
        self.showinfo.side_effect = lambda *args, **kwargs: self.app.import_csv()
        with patch.object(self.store, 'import_products', side_effect=importing) as saving:
            self.app.import_csv()
            saving.assert_called_once()
        self.select.assert_called_once()

    def test_enter_press_release_never_reaches_main_or_global_actions(self):
        self.app.deiconify()
        self.pump()
        escaped = []
        self.app.bind_all('<Return>', lambda _event: escaped.append(True))
        try:
            for button in (self.app.csv_import_button, self.app.csv_template_button,
                           self.app.save_button, self.app.receive_button, self.app.ship_button):
                button.focus_force()
                self.pump()
                for sequence in ('<Return>', '<KeyRelease-Return>', '<KP_Enter>', '<KeyRelease-KP_Enter>'):
                    button.event_generate(sequence)
                self.pump()
        finally:
            self.app.unbind_all('<Return>')
        self.select.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual(escaped, [])
        self.assertEqual(self.store.get_product('OLD').stock, 10)

    def test_pending_enter_after_success_does_not_repeat(self):
        self.app.deiconify()
        self.pump()
        self.app.csv_import_button.focus_force()
        self.pump()
        def enter(*args, **kwargs):
            self.app.csv_import_button.event_generate('<Return>', when='tail')
            self.app.csv_import_button.event_generate('<KeyRelease-Return>', when='tail')
        self.showinfo.side_effect = enter
        self.app.import_csv()
        self.pump()
        self.select.assert_called_once()
        self.assertEqual(len(self.store.list_products()), 3)

    def test_mouse_double_click_opens_one_selection(self):
        self.app.deiconify()
        self.pump()
        button = self.app.csv_import_button
        button.event_generate('<Enter>')
        for sequence, moment in (('<ButtonPress-1>', 1000), ('<ButtonRelease-1>', 1010),
                                 ('<ButtonPress-1>', 1100), ('<ButtonRelease-1>', 1110)):
            button.event_generate(sequence, x=10, y=10, time=moment)
            self.pump()
        self.select.assert_called_once()
        self.assertEqual(len(self.store.list_products()), 3)

    def test_confirmed_snapshot_is_used_even_if_file_changes(self):
        def confirm(*args, **kwargs):
            self.path.write_bytes((HEADER + 'BAD,変更,1,0,99\n').encode('utf-8'))
            return True
        self.askyesno.side_effect = confirm
        self.app.import_csv()
        self.assertEqual([p.code for p in self.store.list_products()], ['0001', '0002', 'OLD'])
        self.assertEqual(self.store.get_product('0001').stock, 24)

    def test_database_failure_hides_sql_and_undoes_real_writes(self):
        self.store._connection.execute('''CREATE TRIGGER fail BEFORE INSERT ON stock_movements
            WHEN NEW.product_code = '0002' BEGIN SELECT RAISE(ABORT, 'private SQL'); END''')
        before = self.snapshot()
        self.app.import_csv()
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn('private SQL', self.showerror.call_args.args[1])
        self.showinfo.assert_not_called()

    def test_real_lock_uses_japanese_error(self):
        lock = sqlite3.connect(self.database)
        self.addCleanup(lock.close)
        lock.execute('BEGIN IMMEDIATE')
        self.store._connection.execute('PRAGMA busy_timeout = 20')
        before = self.snapshot()
        self.app.import_csv()
        lock.rollback()
        self.assertEqual(self.snapshot(), before)
        self.assertIn('DBが使用中', self.showerror.call_args.args[1])
        self.showinfo.assert_not_called()

    def test_refresh_failure_reports_saved_count_without_resubmission(self):
        with patch.object(self.store, 'list_products', side_effect=OSError('private read')):
            self.app.import_csv()
        self.assertEqual(self.store.get_product('0001').stock, 24)
        text = self.showwarning.call_args.args[1]
        self.assertIn('2件', text)
        self.assertIn('保存は完了', text)
        self.assertIn('再取込せず', text)
        self.assertNotIn('private read', text)
        self.showinfo.assert_not_called()

    def test_missing_file_is_safe_and_no_confirmation(self):
        self.select.return_value = str(self.directory / 'missing.csv')
        before = self.snapshot()
        self.app.import_csv()
        self.assertEqual(self.snapshot(), before)
        self.askyesno.assert_not_called()
        self.assertIn('読み込めません', self.showerror.call_args.args[1])

    def test_template_is_bom_header_only_and_does_not_touch_database(self):
        before = self.snapshot()
        self.app.csv_template_button.invoke()
        self.assertEqual((self.directory / 'template.csv').read_bytes(), b'\xef\xbb\xbf' + HEADER.encode('utf-8'))
        self.assertEqual(self.snapshot(), before)

    def test_template_selection_cancel_does_not_create_file(self):
        self.save.return_value = ''
        self.app.save_csv_template()
        self.assertFalse((self.directory / 'template.csv').exists())
        self.showinfo.assert_not_called()

    def test_template_overwrite_cancel_preserves_file(self):
        target = self.directory / 'template.csv'
        target.write_bytes(b'keep')
        self.askyesno.return_value = False
        self.app.save_csv_template()
        self.assertEqual(target.read_bytes(), b'keep')
        self.assertEqual(self.askyesno.call_args.kwargs['default'], 'no')
        self.showinfo.assert_not_called()

    def test_template_explicit_overwrite_and_failure(self):
        target = self.directory / 'template.csv'
        target.write_bytes(b'old')
        self.app.save_csv_template()
        self.assertEqual(target.read_bytes(), b'\xef\xbb\xbf' + HEADER.encode('utf-8'))
        self.save.return_value = str(self.directory / 'missing' / 'template.csv')
        self.showinfo.reset_mock()
        self.app.save_csv_template()
        self.showinfo.assert_not_called()
        self.assertIn('保存できません', self.showerror.call_args.args[1])


if __name__ == '__main__':
    unittest.main()
