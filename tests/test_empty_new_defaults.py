import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import app
from inventory import InventoryStore

class EmptyNewDefaultsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='.test-empty-defaults-', dir=Path(__file__).resolve().parents[1])
        self.addCleanup(tmp.cleanup)
        self.store = InventoryStore(Path(tmp.name) / 'new.sqlite3')
        self.addCleanup(self.store.close)
        self.ui = app.InventoryApp(self.store, db_kind='test')
        self.addCleanup(self.ui.destroy)
        for name in ('showinfo', 'showerror'):
            p = patch('app.messagebox.' + name)
            p.start()
            self.addCleanup(p.stop)

    def assertBlank(self):
        self.assertEqual((self.ui.case_size_var.get(), self.ui.reorder_point_var.get()), ('', ''))

    def test_startup_new_and_deselection(self):
        self.assertBlank()
        self.ui.case_size_var.set('12')
        self.ui.reorder_point_var.set('3')
        self.ui.new_product()
        self.assertBlank()
        self.ui._on_select()
        self.assertBlank()

    def test_save_edit_and_return_to_new(self):
        self.ui.code_var.set('NEW1')
        self.ui.name_var.set('商品')
        self.ui.case_size_var.set('1')
        self.ui.reorder_point_var.set('0')
        self.ui.save_product()
        self.assertEqual(self.store.get_product('NEW1').case_size, 1)
        self.ui.name_var.set('更新')
        self.ui.save_product()
        self.assertEqual((self.ui.case_size_var.get(), self.ui.reorder_point_var.get()), ('1', '0'))
        self.ui.new_product()
        self.assertBlank()
        self.ui.tree.selection_set('NEW1')
        self.ui._on_select()
        self.assertEqual((self.ui.case_size_var.get(), self.ui.reorder_point_var.get()), ('1', '0'))

    def test_required_and_numeric_limits_preserve_input(self):
        for case, point in (('', ''), ('', '0'), ('1', ''), ('0', '0'), ('1', '-1')):
            self.ui.new_product()
            self.ui.code_var.set('BAD001')
            self.ui.name_var.set('商品')
            self.ui.case_size_var.set(case)
            self.ui.reorder_point_var.set(point)
            self.ui.save_product()
            self.assertEqual(self.store.list_products(), [])
            self.assertEqual((self.ui.case_size_var.get(), self.ui.reorder_point_var.get()), (case, point))
