"""使い捨てDBだけで、単価CSVの入出力・原子性・既存データ不変を確認する。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import io
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import backup
from csv_import import (read_product_csv, read_sale_price_update_csv, write_csv_template,
                        write_sale_price_update_template)
from inventory import (CSV_COLUMNS, PRICED_CSV_COLUMNS, SALE_PRICE_UPDATE_COLUMNS,
                       ConflictError, InitialProduct, InventoryStore, MAX_INTEGER,
                       SalePriceUpdate, ValidationError)
from receipts import ReceiptStore
from restore_backup import restore_database
import schema
from suppliers import SupplierStore
from tests.legacy_products import seed_legacy_product


WORKSPACE = Path(__file__).resolve().parents[1]
TABLES = ("products", "product_revisions", "stock_movements", "suppliers",
          "receipt_procurement_revisions", "shipment_revisions", "sqlite_sequence")


class PriceCsvTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-price-csv-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "fresh-v4.sqlite3"
        schema.create_v4_database(self.path)
        self.store = InventoryStore(self.path)
        self.addCleanup(self.store.close)
        self.store.import_products((InitialProduct(2, "A", "ノート", 6, 2, 8, sale_unit_price_yen=100),
                                    InitialProduct(3, "B", "鉛筆", 12, 1, 0, sale_unit_price_yen=200),
                                    InitialProduct(4, "C", "赤ペン", 6, 0, 5)))

    def snapshot(self):
        return {table: tuple(tuple(row) for row in self.store._connection.execute(
            f'SELECT * FROM "{table}" ORDER BY 1,2')) for table in TABLES}

    def csv(self, columns, body, *, bom=False, newline="\n"):
        path = self.directory / "input.csv"
        path.write_bytes((",".join(columns) + newline + body).encode("utf-8-sig" if bom else "utf-8"))
        return path

    def plan(self, *rows):
        return self.store.prepare_sale_price_update(rows or (SalePriceUpdate(2, "A", 500, "設定"),))

    def reject(self, action, exception=ValidationError):
        before = self.snapshot()
        with self.assertRaises(exception):
            action()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.store._connection.in_transaction)

    def assert_protected(self, before):
        after = self.snapshot()
        for table in ("stock_movements", "suppliers", "receipt_procurement_revisions", "shipment_revisions"):
            self.assertEqual(after[table], before[table], table)
        for old, new in zip(before["products"], after["products"]):
            self.assertEqual(old[:5] + old[6:], new[:5] + new[6:])
        self.assertEqual(after["product_revisions"][:len(before["product_revisions"])], before["product_revisions"])
        old_sequences, new_sequences = dict(before["sqlite_sequence"]), dict(after["sqlite_sequence"])
        old_sequences.pop("product_revisions")
        new_sequences.pop("product_revisions")
        self.assertEqual(new_sequences, old_sequences)
        schema.validate_lifecycle_history(self.store._connection)

    def test_six_columns_register_null_zero_positive_and_exact_opening_snapshots(self):
        path = self.csv(PRICED_CSV_COLUMNS, 'N1,新商品1,6,2,1,\nN2,新商品2,12,0,0,0\nN3,新商品3,6,1,4,1280\n', bom=True)
        result = self.store.import_products(read_product_csv(path, allow_sale_price=True))
        self.assertEqual((result.product_count, result.total_stock), (3, 5))
        for code, price, stock in (("N1", None, 1), ("N2", 0, 0), ("N3", 1280, 4)):
            product = self.store.get_product(code)
            self.assertEqual((product.sale_unit_price_yen, product.stock), (price, stock))
            revision = self.store.list_product_history(code).items[0]
            opening = self.store.list_stock_history(product_code=code).items[0]
            self.assertEqual(revision.after.sale_unit_price_yen, price)
            self.assertEqual((opening.kind, opening.quantity_delta, opening.product_revision_id),
                             ("opening", stock, revision.id))
        self.assertTrue(all(row[0] is None for row in self.store._connection.execute(
            "SELECT sale_unit_price_yen FROM stock_movements")))
        schema.validate_lifecycle_history(self.store._connection)

    def test_five_columns_and_price_capability_across_all_versions(self):
        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                path = self.directory / f"version-{version}.sqlite3"
                if version > 1:
                    getattr(schema, f"create_v{version}_database")(path)
                with closing(InventoryStore(path)) as store:
                    old = self.csv(CSV_COLUMNS, "OLD,旧形式,6,0,1\n")
                    store.import_products(read_product_csv(old, allow_sale_price=store.sales_enabled))
                    self.assertIsNone(store.get_product("OLD").sale_unit_price_yen)
                    priced = self.csv(PRICED_CSV_COLUMNS, "NEW,単価付き,6,0,1,0\n")
                    if version < 3:
                        with self.assertRaises(ValidationError):
                            read_product_csv(priced, allow_sale_price=store.sales_enabled)
                        with self.assertRaises(ValidationError):
                            store.import_products((InitialProduct(2, "NEW", "単価付き", 6, 0, 1,
                                                                  sale_unit_price_yen=0),))
                        with self.assertRaises(ValidationError):
                            store.prepare_sale_price_update((SalePriceUpdate(2, "OLD", 1, "設定"),))
                    else:
                        store.import_products(read_product_csv(priced, allow_sale_price=True))
                        plan = store.prepare_sale_price_update((SalePriceUpdate(2, "OLD", 300, "設定"),))
                        self.assertEqual(store.update_sale_prices(plan).changed_count, 1)
                        self.assertEqual((store.get_product("OLD").stock, store.get_product("OLD").sale_unit_price_yen), (1, 300))
                    self.assertEqual(schema.validate_schema(store._connection), version)

    def test_templates_are_distinct_and_old_default_is_identical(self):
        for writer, columns in ((write_csv_template, CSV_COLUMNS),
                                (lambda stream: write_csv_template(stream, include_sale_price=True), PRICED_CSV_COLUMNS),
                                (write_sale_price_update_template, SALE_PRICE_UPDATE_COLUMNS)):
            stream = io.StringIO(newline="")
            writer(stream)
            self.assertEqual(stream.getvalue(), ",".join(columns) + "\r\n")

    def test_invalid_six_column_prices_reject_every_row_with_column_and_line(self):
        for price in ("-1", "1.5", "１", "1e2", "+1", "NULL", str(MAX_INTEGER + 1), "9" * 5000):
            with self.subTest(price=price[:25]):
                path = self.csv(PRICED_CSV_COLUMNS, f"GOOD,正常,6,0,1,100\nBAD,不正,6,0,1,{price}\n")
                before = self.snapshot()
                with self.assertRaisesRegex(ValidationError, "3行目.*販売単価"):
                    read_product_csv(path, allow_sale_price=True)
                self.assertEqual(self.snapshot(), before)

    def test_price_bounds_and_api_revalidation_keep_zero_distinct_from_null(self):
        for index, price in enumerate((None, 0, MAX_INTEGER)):
            code = f"MAX{index}"
            self.store.import_products((InitialProduct(2, code, "境界", 1, 0, 0, sale_unit_price_yen=price),))
            self.assertEqual(self.store.get_product(code).sale_unit_price_yen, price)
        for price in (-1, True, 1.5, MAX_INTEGER + 1):
            self.reject(lambda: self.store.import_products((InitialProduct(2, "BAD", "不正", 1, 0, 0,
                                                                            sale_unit_price_yen=price),)))

    def test_six_column_quoting_bom_and_physical_line_errors(self):
        for bom in (False, True):
            path = self.csv(PRICED_CSV_COLUMNS, 'Q,"商品,\n""限定""",6,0,1,100\n', bom=bom)
            rows = read_product_csv(path, allow_sale_price=True)
            self.assertEqual((rows[0].name, rows[0].sale_unit_price_yen), ('商品,\n"限定"', 100))
        for bad, label in (('B,商品,6,0,1,"閉じない', "販売単価"),
                           ("B,商品,6,0,1\n", "列数"), ("\n", "列数")):
            path = self.csv(PRICED_CSV_COLUMNS, 'Q,"複数\n行",6,0,1,100\n' + bad)
            with self.assertRaisesRegex(ValidationError, f"4行目.*{label}"):
                read_product_csv(path, allow_sale_price=True)

    def test_six_column_duplicate_and_existing_codes_never_update(self):
        path = self.csv(PRICED_CSV_COLUMNS, "X,商品,6,0,1,100\nX,商品,6,0,1,200\n")
        with self.assertRaisesRegex(ValidationError, "3行目.*重複"):
            read_product_csv(path, allow_sale_price=True)
        path = self.csv(PRICED_CSV_COLUMNS, "NEW,新規,6,0,1,100\nA,既存,6,0,1,999\n")
        self.reject(lambda: self.store.import_products(read_product_csv(path, allow_sale_price=True)))

    def test_six_column_history_and_opening_insert_failure_roll_back(self):
        rows = (InitialProduct(2, "N1", "新規", 6, 0, 1, sale_unit_price_yen=100),
                InitialProduct(3, "N2", "新規", 6, 0, 1, sale_unit_price_yen=0))
        for table in ("product_revisions", "stock_movements"):
            self.store._connection.execute(f"CREATE TEMP TRIGGER fail_new BEFORE INSERT ON {table} "
                "WHEN NEW.product_code='N2' BEGIN SELECT RAISE(ABORT,'injected'); END")
            try:
                self.reject(lambda: self.store.import_products(rows), sqlite3.Error)
            finally:
                self.store._connection.execute("DROP TRIGGER fail_new")

    def test_six_column_post_save_price_verification_rolls_back_mismatch(self):
        original = self.store._insert_product
        def wrong_price(*args, **kwargs):
            kwargs["sale_unit_price_yen"] = 999
            return original(*args, **kwargs)
        with patch.object(self.store, "_insert_product", side_effect=wrong_price):
            self.reject(lambda: self.store.import_products((InitialProduct(2, "N", "新規", 6, 0, 1,
                                                                           sale_unit_price_yen=100),)))

    def test_update_csv_operations_and_null_zero_are_explicit(self):
        path = self.csv(SALE_PRICE_UPDATE_COLUMNS, "A,0,設定\nB,,未設定化\nC,,維持\n", bom=True)
        plan = self.store.prepare_sale_price_update(read_sale_price_update_csv(path))
        before = self.snapshot()
        result = self.store.update_sale_prices(plan)
        self.assertEqual((result.changed_count, result.cleared_count, result.unchanged_count), (2, 1, 1))
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 0)
        self.assertIsNone(self.store.get_product("B").sale_unit_price_yen)
        self.assertIsNone(self.store.get_product("C").sale_unit_price_yen)
        self.assert_protected(before)

    def test_update_csv_rejects_invalid_operations_and_prices(self):
        for fields in ("A,,設定", "A,0,維持", "A,1,未設定化", "A,1,不明", "A,1,", "A,-1,設定",
                       "A,1.5,設定", "A,NULL,未設定化", "A,１,設定", f"A,{MAX_INTEGER+1},設定"):
            path = self.csv(SALE_PRICE_UPDATE_COLUMNS, "B,100,設定\n" + fields + "\n")
            before = self.snapshot()
            with self.assertRaisesRegex(ValidationError, "3行目"):
                read_sale_price_update_csv(path)
            self.assertEqual(self.snapshot(), before)

    def test_update_csv_preserves_quote_encoding_header_and_column_checks(self):
        for body in ("A,1,設定,余分\n", "A,1\n", "\n", 'A,1,"設定"x\n', 'A,1,"設定\n'):
            path = self.csv(SALE_PRICE_UPDATE_COLUMNS, body)
            with self.assertRaises(ValidationError):
                read_sale_price_update_csv(path)
        path = self.csv(SALE_PRICE_UPDATE_COLUMNS, "A,1,設定\n")
        path.write_bytes(path.read_bytes().replace("設定".encode(), "設定".encode("cp932")))
        with self.assertRaisesRegex(ValidationError, "文字コード"):
            read_sale_price_update_csv(path)
        for columns in (CSV_COLUMNS, PRICED_CSV_COLUMNS, tuple(reversed(SALE_PRICE_UPDATE_COLUMNS))):
            with self.assertRaisesRegex(ValidationError, "ヘッダー"):
                read_sale_price_update_csv(self.csv(columns, ""))
        with self.assertRaisesRegex(ValidationError, "ヘッダー"):
            read_product_csv(self.csv(SALE_PRICE_UPDATE_COLUMNS, "A,1,設定\n"), allow_sale_price=True)

    def test_unknown_duplicate_and_empty_updates_are_atomic(self):
        for rows in ((SalePriceUpdate(2, "A", 1, "設定"), SalePriceUpdate(3, "MISSING", None, "維持")),
                     (SalePriceUpdate(2, "A", 1, "設定"), SalePriceUpdate(3, "A", 2, "設定")), ()):
            self.reject(lambda: self.store.prepare_sale_price_update(rows))

    def test_preview_is_readonly_and_commit_is_one_transaction(self):
        before = self.snapshot()
        statements = []
        self.store._connection.set_trace_callback(statements.append)
        plan = self.plan(SalePriceUpdate(2, "A", 0, "設定"), SalePriceUpdate(3, "B", None, "未設定化"))
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(any(s.startswith(("INSERT", "UPDATE", "DELETE")) for s in statements))
        statements.clear()
        self.store.update_sale_prices(plan)
        self.assertEqual([s for s in statements if s.startswith(("BEGIN", "COMMIT", "ROLLBACK"))],
                         ["BEGIN IMMEDIATE", "COMMIT"])
        updates = [s for s in statements if s.startswith("UPDATE products SET")]
        self.assertTrue(updates)
        self.assertTrue(all(s.startswith("UPDATE products SET sale_unit_price_yen=") for s in updates))

    def test_same_price_keep_clear_and_reimport_do_not_add_history(self):
        rows = (SalePriceUpdate(2, "A", 100, "設定"), SalePriceUpdate(3, "B", None, "維持"),
                SalePriceUpdate(4, "C", None, "未設定化"))
        before = self.snapshot()
        self.assertEqual(self.store.update_sale_prices(self.plan(*rows)).changed_count, 0)
        self.assertEqual(self.snapshot(), before)
        changed = (SalePriceUpdate(2, "A", 777, "設定"),)
        self.store.update_sale_prices(self.plan(*changed))
        before = self.snapshot()
        self.assertEqual(self.store.update_sale_prices(self.plan(*changed)).unchanged_count, 1)
        self.assertEqual(self.snapshot(), before)

    def test_inactive_and_old_format_codes_preserve_state_and_stock(self):
        seed_legacy_product(self.store, "LEGACY-007", "旧コード", 8, 3)
        self.store.deactivate_product("A")
        plan = self.plan(SalePriceUpdate(2, "LEGACY-007", 0, "設定"), SalePriceUpdate(3, "A", 500, "設定"))
        before = self.snapshot()
        self.store.update_sale_prices(plan)
        self.assertFalse(self.store.get_product("A").is_active)
        self.assertEqual(self.store.get_product("LEGACY-007").sale_unit_price_yen, 0)
        self.assert_protected(before)

    def test_605_updates_keep_every_initial_stock_and_share_one_timestamp(self):
        self.store.import_products(tuple(InitialProduct(i+2, f"S{i+1:05d}", f"商品{i+1}", 6, 0, 1)
                                         for i in range(605)))
        rows = tuple(SalePriceUpdate(i+2, f"S{i+1:05d}", i, "設定") for i in range(605))
        before = self.snapshot()
        result = self.store.update_sale_prices(self.store.prepare_sale_price_update(rows))
        self.assertEqual(result.changed_count, 605)
        for i in range(605):
            product = self.store.get_product(f"S{i+1:05d}")
            self.assertEqual((product.stock, product.sale_unit_price_yen), (1, i))
        revisions = self.snapshot()["product_revisions"][len(before["product_revisions"]):]
        self.assertEqual(len(revisions), 605)
        self.assertEqual(len({row[4] for row in revisions}), 1)
        self.assert_protected(before)

    def test_unknown_code_on_last_of_605_rows_writes_nothing(self):
        self.store.import_products(tuple(InitialProduct(i+2, f"S{i+1:05d}", f"商品{i+1}", 6, 0, 1)
                                         for i in range(605)))
        rows = tuple(SalePriceUpdate(i+2, f"S{i+1:05d}" if i < 604 else "MISSING", 1, "設定")
                     for i in range(605))
        self.reject(lambda: self.store.prepare_sale_price_update(rows))

    def test_concurrent_master_edit_and_round_trip_price_change_are_detected(self):
        for round_trip in (False, True):
            plan = self.plan()
            original_price = plan[0].product.sale_unit_price_yen
            prices = (original_price + 10, original_price) if round_trip else (original_price + 10,)
            with closing(InventoryStore(self.path)) as other:
                for price in prices:
                    product = other.get_product("A")
                    other.update_product("A", product.name, product.case_size, product.reorder_point,
                                         sale_unit_price_yen=price)
            if round_trip:
                self.assertEqual(self.store.get_product("A").sale_unit_price_yen, original_price)
            self.reject(lambda: self.store.update_sale_prices(plan), ConflictError)

    def test_same_value_noop_still_checks_the_master_revision(self):
        plan = self.plan(SalePriceUpdate(2, "A", 100, "設定"))
        self.store.deactivate_product("A")
        self.store.reactivate_product("A")
        self.reject(lambda: self.store.update_sale_prices(plan), ConflictError)

    def test_deleted_and_recreated_identical_product_is_a_conflict(self):
        self.store.add_product("EMPTY", "同一商品名", 6, 0, sale_unit_price_yen=100)
        plan = self.plan(SalePriceUpdate(2, "EMPTY", 200, "設定"))
        with closing(InventoryStore(self.path)) as other:
            other.delete_product("EMPTY")
            other.add_product("EMPTY", "同一商品名", 6, 0, sale_unit_price_yen=100)
        self.reject(lambda: self.store.update_sale_prices(plan), ConflictError)
        plan = self.plan(SalePriceUpdate(2, "EMPTY", 200, "設定"))
        self.store.delete_product("EMPTY")
        self.reject(lambda: self.store.update_sale_prices(plan), ConflictError)

    def test_stock_only_changes_are_preserved(self):
        plan = self.plan()
        with closing(InventoryStore(self.path)) as other:
            other.receive("A", bottles=3)
            other.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=100)
        before = self.snapshot()
        self.store.update_sale_prices(plan)
        self.assertEqual((self.store.get_product("A").stock, self.store.get_product("A").sale_unit_price_yen), (10, 500))
        self.assert_protected(before)

    def test_failure_on_later_update_or_history_rolls_back_all_rows(self):
        plan = self.plan(SalePriceUpdate(2, "A", 500, "設定"), SalePriceUpdate(3, "B", 600, "設定"))
        for table, event, key in (("products", "UPDATE OF sale_unit_price_yen", "code"),
                                  ("product_revisions", "INSERT", "product_code")):
            self.store._connection.execute(f"CREATE TEMP TRIGGER fail_batch BEFORE {event} ON {table} "
                f"WHEN NEW.{key}='B' BEGIN SELECT RAISE(ABORT,'injected batch failure'); END")
            try:
                self.reject(lambda: self.store.update_sale_prices(plan), sqlite3.Error)
            finally:
                self.store._connection.execute("DROP TRIGGER fail_batch")

    def test_commit_failure_rolls_back_every_table_and_sequence(self):
        plan = self.plan(SalePriceUpdate(2, "A", 500, "設定"), SalePriceUpdate(3, "B", 600, "設定"))
        commits = []
        def deny_commit(action, argument, *_args):
            if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
                commits.append(argument)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.store._connection.set_authorizer(deny_commit)
        try:
            self.reject(lambda: self.store.update_sale_prices(plan), sqlite3.Error)
        finally:
            self.store._connection.set_authorizer(None)
        self.assertEqual(commits, ["COMMIT"])

    def test_write_lock_failure_leaves_the_batch_unchanged(self):
        plan = self.plan()
        with closing(InventoryStore(self.path)) as other:
            other._connection.execute("BEGIN IMMEDIATE")
            self.store._connection.execute("PRAGMA busy_timeout=20")
            try:
                self.reject(lambda: self.store.update_sale_prices(plan), schema.DatabaseBusyError)
            finally:
                other._connection.rollback()

    def test_post_save_verification_failure_rolls_back_the_batch(self):
        plan = self.plan()
        with patch.object(self.store, "_record_product_revision", return_value=None):
            self.reject(lambda: self.store.update_sale_prices(plan))

    def test_two_prepared_batches_commit_only_once(self):
        barrier = Barrier(2)
        def update():
            with closing(InventoryStore(self.path)) as store:
                plan = store.prepare_sale_price_update((SalePriceUpdate(2, "A", 500, "設定"),))
                barrier.wait(timeout=10)
                try:
                    store.update_sale_prices(plan)
                    return "saved"
                except ConflictError:
                    return "conflict"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(lambda _: update(), range(2))), ["saved", "conflict"])
        self.assertEqual(len(self.store.list_product_history("A").items), 2)

    def test_sales_procurement_other_products_and_old_history_are_unchanged(self):
        with closing(SupplierStore(self.path)) as suppliers, closing(ReceiptStore(self.path)) as receipts:
            supplier = suppliers.add_supplier("共有仕入先")
            receipts.receive("A", bottles=2, supplier_id=supplier.id, purchase_total_yen=1000)
            receipt = self.store.list_stock_history(kind="receipt").items[0].id
            receipts.revise_procurement(receipt, expected_revision_no=0, purchase_total_yen=1200, reason="伝票訂正")
        for month, price in (("2026-10", 100), ("2026-11", 0), ("2026-11", None)):
            with patch("schema.current_timestamps", return_value=(month+"-01", month+"-01T00:00:00Z")):
                self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=price)
        shipment = self.store.list_stock_history(kind="shipment").items[0].id
        self.store.confirm_sale_price(shipment, expected_revision_no=0, sale_unit_price_yen=150)
        summaries = [self.store.sales_summary(month) for month in ("2026-10", "2026-11")]
        before = self.snapshot()
        self.store.update_sale_prices(self.plan())
        self.assertEqual([self.store.sales_summary(month) for month in ("2026-10", "2026-11")], summaries)
        self.assertEqual(self.store.get_product("B").sale_unit_price_yen, 200)
        self.assert_protected(before)

    def test_backup_restore_keeps_updated_prices_and_schema(self):
        self.store.deactivate_product("B")
        self.store.update_sale_prices(self.plan(SalePriceUpdate(2, "A", 0, "設定"),
                                                SalePriceUpdate(3, "B", None, "未設定化")))
        expected = backup.validate_database(self.path)
        restored = self.directory / "new-restored.sqlite3"
        restore_database(self.path, restored)
        self.assertEqual(backup.validate_database(restored), expected)
        with closing(InventoryStore(restored)) as store:
            self.assertEqual(store.get_product("A").sale_unit_price_yen, 0)
            self.assertIsNone(store.get_product("B").sale_unit_price_yen)
            self.assertFalse(store.get_product("B").is_active)
            self.assertEqual(schema.validate_schema(store._connection), 4)

    def test_v3_batch_null_zero_history_and_backup_restore_are_compatible(self):
        path = self.directory / "fresh-v3.sqlite3"
        schema.create_v3_database(path)
        with closing(InventoryStore(path)) as store:
            store.import_products((InitialProduct(2, "X", "商品X", 6, 0, 1, sale_unit_price_yen=100),
                                   InitialProduct(3, "Y", "商品Y", 6, 0, 1, sale_unit_price_yen=200)))
            plan = store.prepare_sale_price_update((SalePriceUpdate(2, "X", 0, "設定"),
                                                    SalePriceUpdate(3, "Y", None, "未設定化")))
            self.assertEqual(store.update_sale_prices(plan).changed_count, 2)
            self.assertEqual(store.list_product_history("X").items[0].after.sale_unit_price_yen, 0)
            self.assertIsNone(store.list_product_history("Y").items[0].after.sale_unit_price_yen)
            expected = backup.validate_database(path)
        restored = self.directory / "new-restored-v3.sqlite3"
        restore_database(path, restored)
        self.assertEqual(backup.validate_database(restored), expected)
        with closing(InventoryStore(restored)) as store:
            self.assertEqual((store.get_product("X").stock, store.get_product("Y").stock), (1, 1))
            self.assertEqual(schema.validate_schema(store._connection), 3)

    def test_new_product_six_column_import_preserves_existing_sales_and_procurement(self):
        self.store.ship("A", 1, shipment_kind="SALE", sale_unit_price_yen=100)
        before = self.snapshot()
        summary = self.store.sales_summary()
        path = self.csv(PRICED_CSV_COLUMNS, "NEW,新商品,6,0,1,1280\n")
        self.store.import_products(read_product_csv(path, allow_sale_price=True))
        after = self.snapshot()
        old_products = {row[0]: row for row in before["products"]}
        for row in after["products"]:
            if row[0] in old_products:
                self.assertEqual(row, old_products[row[0]])
        for table in ("shipment_revisions", "receipt_procurement_revisions", "suppliers"):
            self.assertEqual(after[table], before[table])
        self.assertEqual(after["stock_movements"][:len(before["stock_movements"])], before["stock_movements"])
        self.assertEqual(self.store.sales_summary(), summary)

    def test_changed_file_after_preview_does_not_replace_the_plan(self):
        path = self.csv(SALE_PRICE_UPDATE_COLUMNS, "A,500,設定\n")
        plan = self.store.prepare_sale_price_update(read_sale_price_update_csv(path))
        path.write_text("変更された別ファイル", encoding="utf-8")
        self.store.update_sale_prices(plan)
        self.assertEqual(self.store.get_product("A").sale_unit_price_yen, 500)

    def test_invalid_and_modified_plan_is_revalidated_before_any_write(self):
        plan = self.plan()
        for invalid in ((), (plan[0], plan[0]), (replace(plan[0], revision_id=True),),
                        (replace(plan[0], row=replace(plan[0].row, sale_unit_price_yen=-1)),)):
            self.reject(lambda: self.store.update_sale_prices(invalid))
