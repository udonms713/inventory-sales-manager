"""Product creation boundaries reject invalid codes before any persistent change."""

from dataclasses import replace
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest

from inventory import (InitialProduct, InventoryStore, ValidationError,
                       validate_initial_products)


VALID_CODES = ("W00001", "0001", "ABC123", "A", "a", "0")
INVALID_CODES = ("ABC1234", " W00001 ", " 0001 ", "Ａ１", "NOTE-001", "", "A_B", "A\n")


class ProductCodeApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-code-api-",
                                                dir=Path(__file__).resolve().parents[1])
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "new.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("KEEP", "既存正常商品", 6, 0)
        self.store.receive("KEEP", 0, 3)

    @contextmanager
    def isolated_case(self, index):
        original = self.store
        self.store = InventoryStore(self.directory / f"case-{index}.sqlite3")
        try:
            self.store.add_product("KEEP", "既存正常商品", 6, 0)
            self.store.receive("KEEP", 0, 3)
            yield
        finally:
            self.store.close()
            self.store = original

    def snapshot(self):
        return tuple(tuple(tuple(row) for row in self.store._connection.execute(
            f"SELECT * FROM {table} ORDER BY 1")) for table in
            ("products", "product_revisions", "stock_movements", "sqlite_sequence"))

    def rows(self, code):
        return (InitialProduct(2, "GOOD", "正常商品", 6, 0, 2),
                InitialProduct(3, code, "コード検証商品", 6, 0, 1))

    def assert_persisted(self, code):
        with self.subTest(persisted=code):
            other = InventoryStore(self.database)
            try:
                self.assertEqual(other.get_product(code).code, code)
                self.assertIn(code, [product.code for product in other.list_products(code)])
                self.assertEqual([row.product_code for row in other.list_product_history(code).items], [code])
                value = other._connection.execute(
                    "SELECT code, typeof(code) FROM products WHERE code=?", (code,)).fetchone()
                self.assertEqual(tuple(value), (code, "text"))
            finally:
                other.close()

    def test_add_product_accepts_valid_codes_without_conversion(self):
        for code in VALID_CODES:
            self.store.add_product(code, "正常商品", 6, 0)
            self.assert_persisted(code)

    def test_add_product_rejects_invalid_codes_with_no_product_history_or_sequence_change(self):
        for index, code in enumerate(INVALID_CODES):
            with self.subTest(code=repr(code)), self.isolated_case(index):
                before = self.snapshot()
                with self.assertRaisesRegex(ValidationError, "商品コード"):
                    self.store.add_product(code, "正常商品", 6, 0)
                self.assertEqual(self.snapshot(), before)

    def test_direct_initial_product_validation_rejects_invalid_codes_with_line_and_column(self):
        for code in INVALID_CODES:
            with self.subTest(code=repr(code)):
                with self.assertRaisesRegex(ValidationError, "3行目.*商品コード"):
                    validate_initial_products(self.rows(code))

    def test_low_level_insert_rejects_invalid_code_without_any_persistent_change(self):
        before = self.snapshot()
        with self.assertRaisesRegex(ValidationError, "商品コード"):
            with self.store._history_write():
                self.store._insert_product("ABC1234", "正常商品", 6, 0)
        self.assertEqual(self.snapshot(), before)

    def test_prepare_import_rejects_direct_invalid_rows_without_mutation(self):
        before = self.snapshot()
        for code in INVALID_CODES:
            with self.subTest(code=repr(code)):
                with self.assertRaisesRegex(ValidationError, "3行目.*商品コード"):
                    self.store.prepare_product_import(self.rows(code))
                self.assertEqual(self.snapshot(), before)

    def test_import_rejects_direct_invalid_rows_without_partial_batch_or_history(self):
        for index, code in enumerate(INVALID_CODES):
            with self.subTest(code=repr(code)), self.isolated_case(index):
                before = self.snapshot()
                with self.assertRaisesRegex(ValidationError, "3行目.*商品コード"):
                    self.store.import_products(self.rows(code))
                self.assertEqual(self.snapshot(), before)

    def test_prepare_and_import_accept_valid_codes_and_preserve_opening_history(self):
        rows = tuple(InitialProduct(index, code, "正常商品", 6, 0, index)
                     for index, code in enumerate(VALID_CODES, 2))
        before = self.snapshot()
        prepared = self.store.prepare_product_import(rows)
        self.assertEqual(prepared, rows)
        self.assertEqual(self.snapshot(), before)
        result = self.store.import_products(prepared)
        self.assertEqual((result.product_count, result.total_stock),
                         (len(rows), sum(row.stock for row in rows)))
        for row in rows:
            self.assert_persisted(row.code)
            history = self.store.list_stock_history(product_code=row.code).items
            self.assertEqual([(item.kind, item.product_code, item.quantity_delta) for item in history],
                             [("opening", row.code, row.stock)])

    def test_import_revalidates_replaced_rows_after_valid_preview(self):
        rows = self.store.prepare_product_import((InitialProduct(2, "NEW", "正常商品", 6, 0, 1),))
        before = self.snapshot()
        with self.assertRaisesRegex(ValidationError, "2行目.*商品コード"):
            self.store.import_products((replace(rows[0], code=" ABC1234 "),))
        self.assertEqual(self.snapshot(), before)

    def test_direct_import_duplicate_checks_preserve_case_and_atomicity(self):
        for rows, pattern in ((self.rows("GOOD"), "3行目.*商品コード.*重複"),
                              (self.rows("KEEP"), "3行目.*商品コード.*重複")):
            before = self.snapshot()
            with self.assertRaisesRegex(ValidationError, pattern):
                self.store.import_products(rows)
            self.assertEqual(self.snapshot(), before)
        self.store.import_products((InitialProduct(2, "keep", "別商品", 6, 0, 0),))
        self.assertEqual({product.code for product in self.store.list_products()}, {"KEEP", "keep"})
