"""Acceptance and data-integrity checks using temporary on-disk databases."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from threading import Barrier
import unittest

from inventory import InventoryStore, ValidationError
from tests.legacy_products import seed_legacy_product


WORKSPACE = Path(__file__).resolve().parents[1]
MAX_INTEGER = 2**63 - 1


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix=".test-inventory-", dir=WORKSPACE
        )
        self.addCleanup(self.temporary_directory.cleanup)
        self.database = Path(self.temporary_directory.name) / "inventory.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)

    def register(self, code="NOTE01", name="手帳小"):
        return self.store.add_product(code, name, "6", "5")

    def assert_rejected_without_changes(self, action):
        before = self.store.list_products()
        with self.assertRaises(ValidationError):
            action()
        self.assertEqual(self.store.list_products(), before)

    def test_ac1_register_product_with_zero_stock(self):
        product = self.register()
        self.assertEqual(
            (product.code, product.name, product.case_size,
             product.reorder_point, product.stock),
            ("NOTE01", "手帳小", 6, 5, 0),
        )
        self.assertEqual(self.store.list_products(), [product])

    def test_ac2_edit_details_without_changing_stock_or_code(self):
        self.register()
        self.store.receive("NOTE01", "1", "2")
        edited = self.store.update_product("NOTE01", "手帳大", "12", "7")
        self.assertEqual(
            (edited.code, edited.name, edited.case_size,
             edited.reorder_point, edited.stock),
            ("NOTE01", "手帳大", 12, 7, 8),
        )
        self.assertEqual(self.store.get_product("NOTE01"), edited)
        self.assertEqual(self.store.receive("NOTE01", "1", "0").stock, 20)

    def test_ac3_search_code_name_and_clear_search(self):
        first = self.register()
        second = self.register("CLIP02", "紙テープ")
        self.assertEqual(self.store.list_products("TE0"), [first])
        self.assertEqual(self.store.list_products("帳"), [first])
        self.assertEqual(self.store.list_products("テープ"), [second])
        self.assertEqual(self.store.list_products("存在しない"), [])
        self.assertCountEqual(self.store.list_products(""), [first, second])

    def test_search_treats_sql_wildcards_as_literal_characters(self):
        percent = seed_legacy_product(self.store, "P%01", "割引商品", 6, 5)
        underscore = seed_legacy_product(self.store, "P_02", "限定商品", 6, 5)
        self.register("PLAIN", "通常商品")
        self.assertEqual(self.store.list_products("%"), [percent])
        self.assertEqual(self.store.list_products("_"), [underscore])

    def test_ac4_receive_cases_and_units(self):
        self.register()
        self.assertEqual(self.store.receive("NOTE01", "1", "2").stock, 8)
        self.assertEqual(self.store.get_product("NOTE01").stock, 8)

    def test_receive_blank_component_is_zero(self):
        self.register()
        self.assertEqual(self.store.receive("NOTE01", "", "2").stock, 2)
        self.assertEqual(self.store.receive("NOTE01", "1", "").stock, 8)
        self.assertEqual(self.store.receive("NOTE01", " ", "1").stock, 9)

    def test_ac5_ship_units(self):
        self.register()
        self.store.receive("NOTE01", "1", "2")
        self.assertEqual(self.store.ship("NOTE01", "3").stock, 5)
        self.assertEqual(self.store.get_product("NOTE01").stock, 5)

    def test_ship_entire_stock_is_allowed(self):
        self.register()
        self.store.receive("NOTE01", "1", "2")
        self.assertEqual(self.store.ship("NOTE01", "8").stock, 0)

    def test_ac6_reject_invalid_registration_and_duplicate_code(self):
        self.register()
        bad_products = [
            ("", "商品", "6", "5"),
            ("   ", "商品", "6", "5"),
            ("NEW", "", "6", "5"),
            ("NEW", "   ", "6", "5"),
            ("NOTE01", "重複商品", "6", "5"),
            (" NOTE01 ", "重複商品", "6", "5"),
        ]
        for arguments in bad_products:
            with self.subTest(arguments=arguments):
                self.assert_rejected_without_changes(
                    lambda arguments=arguments: self.store.add_product(*arguments)
                )
        for value in ("", "0", "-1", "1.5", "abc", "+1", True, 1.5):
            with self.subTest(case_size=value):
                self.assert_rejected_without_changes(
                    lambda value=value: self.store.add_product("NEW", "商品", value, "5")
                )
        for value in ("", "-1", "0.5", "abc", "+1", True, 1.5):
            with self.subTest(reorder_point=value):
                self.assert_rejected_without_changes(
                    lambda value=value: self.store.add_product("NEW", "商品", "6", value)
                )

    def test_ac6_reject_invalid_edit_without_partial_changes(self):
        self.register()
        self.store.receive("NOTE01", "1", "2")
        for name, case_size, reorder_point in (
            ("", "12", "7"),
            ("変更後", "0", "7"),
            ("変更後", "-1", "7"),
            ("変更後", "1.5", "7"),
            ("変更後", "12", "-1"),
            ("変更後", "12", "0.5"),
        ):
            with self.subTest(name=name, case_size=case_size, reorder_point=reorder_point):
                self.assert_rejected_without_changes(
                    lambda name=name, case_size=case_size, reorder_point=reorder_point:
                    self.store.update_product("NOTE01", name, case_size, reorder_point)
                )

    def test_ac6_reject_zero_negative_decimal_and_invalid_receipts(self):
        self.register()
        self.store.receive("NOTE01", "1", "2")
        invalid_receipts = [
            ("", ""), ("0", "0"), ("-1", "0"), ("0", "-1"),
            ("1.5", "0"), ("0", "1.5"), ("abc", "1"),
            ("1", "abc"), ("+1", "0"), (True, "0"),
            ("0", 1.5),
        ]
        for cases, units in invalid_receipts:
            with self.subTest(cases=cases, units=units):
                self.assert_rejected_without_changes(
                    lambda cases=cases, units=units:
                    self.store.receive("NOTE01", cases, units)
                )

    def test_ac6_reject_invalid_or_excessive_shipments(self):
        self.register()
        self.store.receive("NOTE01", "1", "2")
        for value in ("", "0", "-1", "1.5", "9", "abc", "+1", True, 1.5):
            with self.subTest(units=value):
                self.assert_rejected_without_changes(
                    lambda value=value: self.store.ship("NOTE01", value)
                )

    def test_missing_product_cannot_be_edited_or_moved(self):
        self.register()
        actions = [
            lambda: self.store.get_product("MISSING"),
            lambda: self.store.update_product("MISSING", "商品", "6", "5"),
            lambda: self.store.receive("MISSING", "1", "0"),
            lambda: self.store.ship("MISSING", "1"),
        ]
        for index, action in enumerate(actions):
            with self.subTest(action=index):
                self.assert_rejected_without_changes(action)

    def test_ac7_reorder_at_boundary_then_clear_after_receipt(self):
        self.register()
        self.store.receive("NOTE01", "1", "2")
        at_boundary = self.store.ship("NOTE01", "3")
        self.assertEqual(at_boundary.stock, 5)
        self.assertTrue(at_boundary.needs_reorder)
        above_boundary = self.store.receive("NOTE01", "", "1")
        self.assertEqual(above_boundary.stock, 6)
        self.assertFalse(above_boundary.needs_reorder)

    def test_ac8_product_details_and_stock_survive_reopen(self):
        self.register()
        self.store.receive("NOTE01", "1", "2")
        expected = self.store.update_product("NOTE01", "手帳大", "12", "7")
        self.store.close()
        reopened = InventoryStore(self.database)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get_product("NOTE01"), expected)
        self.assertEqual(reopened.list_products(), [expected])

    def test_minimum_fields_and_trimmed_text(self):
        product = self.store.add_product("MIN", " 商品 ", " 1 ", " 0 ")
        self.assertEqual(
            (product.code, product.name, product.case_size, product.reorder_point),
            ("MIN", "商品", 1, 0),
        )
        self.assertTrue(product.needs_reorder)

    def test_integer_overflow_is_rejected_without_changes(self):
        self.register()
        too_large = str(MAX_INTEGER + 1)
        for field in ("case_size", "reorder_point"):
            with self.subTest(field=field):
                fields = dict(code="NEW", name="商品", case_size="6", reorder_point="5")
                fields[field] = too_large
                self.assert_rejected_without_changes(lambda fields=fields: self.store.add_product(**fields))
        self.assert_rejected_without_changes(
            lambda: self.store.receive("NOTE01", str(MAX_INTEGER), "0")
        )
        self.store.receive("NOTE01", "0", "1")
        self.assert_rejected_without_changes(
            lambda: self.store.receive("NOTE01", "0", str(MAX_INTEGER))
        )
        self.assert_rejected_without_changes(
            lambda: self.store.ship("NOTE01", too_large)
        )

    def test_concurrent_receipts_do_not_lose_stock(self):
        self.register()
        barrier = Barrier(2)

        def receive_many():
            connection = InventoryStore(self.database)
            try:
                barrier.wait(timeout=10)
                for _ in range(20):
                    connection.receive("NOTE01", "0", "1")
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(receive_many) for _ in range(2)]
            for future in futures:
                future.result(timeout=20)
        self.assertEqual(self.store.get_product("NOTE01").stock, 40)

    def test_concurrent_shipments_cannot_make_stock_negative(self):
        self.register()
        self.store.receive("NOTE01", "0", "10")
        barrier = Barrier(2)

        def ship_seven():
            connection = InventoryStore(self.database)
            try:
                barrier.wait(timeout=10)
                try:
                    connection.ship("NOTE01", "7")
                    return "accepted"
                except ValidationError:
                    return "rejected"
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(ship_seven) for _ in range(2)]
            results = [future.result(timeout=20) for future in futures]
        self.assertCountEqual(results, ["accepted", "rejected"])
        self.assertEqual(self.store.get_product("NOTE01").stock, 3)


if __name__ == "__main__":
    unittest.main()
