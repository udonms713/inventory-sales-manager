"""New-code validation with valid non-code fields and fresh disposable data."""

import csv
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import InventoryApp
from csv_import import read_product_csv
from inventory import CSV_COLUMNS, InventoryStore, ValidationError
from tests.legacy_products import seed_legacy_product
from tests.test_product_code_api import INVALID_CODES, VALID_CODES


class ProductCodeContractTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-code-contract-",
                                                dir=Path(__file__).resolve().parents[1])
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "new.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.ui = InventoryApp(self.store, db_kind="test")
        self.addCleanup(self.ui.destroy)
        for name in ("showinfo", "showerror"):
            patcher = patch("app.messagebox." + name)
            mocked = patcher.start()
            self.addCleanup(patcher.stop)
            if name == "showerror":
                self.error = mocked

    def prepare_gui(self, code):
        self.ui.new_product()
        self.ui.code_var.set(code)
        self.ui.name_var.set("コード確認商品")
        self.ui.case_size_var.set("6")
        self.ui.reorder_point_var.set("0")

    def csv_rows(self, code, *, preceding=""):
        path = self.directory / "input.csv"
        with path.open("w", encoding="utf-8", newline="") as stream:
            stream.write(",".join(CSV_COLUMNS) + "\n" + preceding)
            csv.writer(stream).writerow((code, "コード確認商品", 6, 0, 0))
        return read_product_csv(path)

    def assert_persisted(self, code):
        other = InventoryStore(self.database)
        try:
            self.assertEqual(other.get_product(code).code, code)
            # Main-window search is a substring search: 0001 also finds W00001.
            self.assertIn(code, [p.code for p in other.list_products(code)])
            history = other.list_product_history(product_code=code).items
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0].product_code, code)
            row = other._connection.execute(
                "SELECT code, typeof(code) FROM products WHERE code=?", (code,)).fetchone()
            self.assertEqual(tuple(row), (code, "text"))
        finally:
            other.close()

    def test_gui_accepts_business_numeric_and_general_codes_as_text(self):
        for code in VALID_CODES:
            with self.subTest(code=code):
                self.prepare_gui(code)
                self.ui.save_product()
                self.error.assert_not_called()
                self.assert_persisted(code)

    def test_csv_accepts_business_numeric_and_general_codes_as_text(self):
        for code in VALID_CODES:
            with self.subTest(code=code):
                self.store.import_products(self.csv_rows(code))
                self.assert_persisted(code)
                movement = self.store.list_stock_history(product_code=code).items[0]
                self.assertEqual((movement.kind, movement.product_code), ("opening", code))

    def test_gui_rejects_only_the_code_before_calling_write_api(self):
        for code in INVALID_CODES:
            with self.subTest(code=code):
                self.prepare_gui(code)
                self.error.reset_mock()
                with patch.object(self.store, "add_product", wraps=self.store.add_product) as write:
                    self.ui.save_product()
                write.assert_not_called()
                self.error.assert_called_once()
                self.assertIn("商品コード", self.error.call_args.args[1])
                self.assertEqual(self.store.list_products(), [])

    def test_csv_code_errors_keep_line_column_and_entire_batch_unwritten(self):
        for code in INVALID_CODES:
            with self.subTest(code=code):
                with self.assertRaisesRegex(ValidationError, "3行目.*商品コード"):
                    self.store.import_products(self.csv_rows(
                        code, preceding="GOOD,正常商品,6,0,0\n"))
                self.assertEqual(self.store.list_products(), [])
                self.assertEqual(self.store.list_product_history().items, ())
                self.assertEqual(self.store.list_stock_history().items, ())

    def test_existing_hyphenated_code_can_be_viewed_edited_and_searched(self):
        for code in ("NOTE-001", "LEGACY0001"):
            with self.subTest(code=code):
                seed_legacy_product(self.store, code, "旧商品", 6, 0)
                self.ui.refresh_products(preferred_code=code)
                self.ui.name_var.set("旧商品の編集")
                self.ui.save_product()
                self.error.assert_not_called()
                self.assertEqual(self.store.get_product(code).name, "旧商品の編集")
                self.assertEqual([p.code for p in self.store.list_products(code)], [code])
                self.assertEqual([h.product_code for h in self.store.list_product_history(
                    product_code=code).items], [code, code])

    def test_case_remains_distinct_in_gui_and_csv_and_duplicates_are_rejected(self):
        self.prepare_gui("W00001")
        self.ui.save_product()
        self.store.import_products(self.csv_rows("w00001"))
        self.assertEqual({p.code for p in self.store.list_products("00001")},
                         {"W00001", "w00001"})
        self.prepare_gui("W00001")
        self.ui.save_product()
        self.assertIn("重複", self.error.call_args.args[1])
        with self.assertRaisesRegex(ValidationError, "重複"):
            self.store.import_products(self.csv_rows("w00001"))
        self.assertEqual(len(self.store.list_products()), 2)

    def test_gui_accepts_six_characters_and_rejects_seven_before_write(self):
        self.prepare_gui("ABC123")
        self.ui.save_product()
        self.assert_persisted("ABC123")
        self.prepare_gui("ABC1234")
        self.error.reset_mock()
        with patch.object(self.store, "add_product", wraps=self.store.add_product) as write:
            self.ui.save_product()
        write.assert_not_called()
        self.error.assert_called_once()
        self.assertIn("6", self.error.call_args.args[1])
        self.assertEqual([p.code for p in self.store.list_products()], ["ABC123"])

    def test_csv_accepts_six_characters_and_rejects_seven_atomically(self):
        self.store.import_products(self.csv_rows("ABC123"))
        self.assert_persisted("ABC123")
        with self.assertRaisesRegex(ValidationError, "3行目.*商品コード.*6"):
            self.store.import_products(self.csv_rows(
                "ABC1234", preceding="GOOD,正常商品,6,0,0\n"))
        self.assertEqual([p.code for p in self.store.list_products()], ["ABC123"])
