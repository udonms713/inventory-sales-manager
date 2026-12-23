"""v2 receipt API acceptance using only new, disposable databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Barrier
from unittest.mock import patch

from inventory import ConflictError, InventoryStore, MAX_INTEGER, ValidationError
from migrate_v1_to_v2 import migrate_v1_to_v2
from receipts import ReceiptStore
import schema
from suppliers import SupplierStore
from tests.test_schema_v2 import ProcurementFixture


class ReceiptStoreTests(ProcurementFixture):
    def setUp(self):
        super().setUp()
        self.receipts = ReceiptStore(self.database)
        self.addCleanup(self.receipts.close)

    def assert_rejected(self, operation, error=ValidationError):
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        with self.assertRaises(error):
            operation()
        self.assertFalse(self.receipts._connection.in_transaction)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_optional_fields_boundaries_and_revision_zero_survive_reopening(self):
        timestamps = ("2026-11-11", "2026-11-10T15:01:02.123456Z")
        versions = self.snapshot()["product_revisions"]
        options = ({}, {"supplier_id": self.a}, {"purchase_total_yen": 123},
                   {"supplier_id": self.b, "purchase_total_yen": 456},
                   {"purchase_total_yen": 0}, {"purchase_total_yen": 9_999_999},
                   {"supplier_id": None, "purchase_total_yen": None})
        for index, fields in enumerate(options, 1):
            with self.subTest(fields=fields), patch("schema.current_timestamps", return_value=timestamps):
                result = self.receipts.receive("A", " 1 ", "02", **fields)
                self.assertEqual(result.stock, 8 * index)
                movement = self.connection.execute(
                    "SELECT * FROM stock_movements ORDER BY id DESC LIMIT 1").fetchone()
                supplier_id = fields.get("supplier_id")
                name = {self.a: "A商店", self.b: "B商店", None: None}[supplier_id]
                amount = fields.get("purchase_total_yen")
                self.assertEqual((movement["product_code"], movement["product_revision_id"],
                                  movement["kind"], movement["quantity_delta"],
                                  movement["receive_cases"], movement["receive_bottles"],
                                  movement["case_size_at_receipt"], movement["supplier"],
                                  movement["purchase_total_yen"], movement["sale_unit_price_yen"]),
                                 ("A", self.product_revision, "receipt", 8, 1, 2, 6, name, amount, None))
                revisions = self.connection.execute(
                    "SELECT * FROM receipt_procurement_revisions WHERE receipt_movement_id = ?",
                    (movement["id"],)).fetchall()
                self.assertEqual([tuple(row) for row in revisions],
                                 [(movement["id"], 0, supplier_id, name, amount, None, *timestamps)])
                self.assertEqual((movement["business_date"], movement["recorded_at"]), timestamps)
        self.assertEqual(self.snapshot()["product_revisions"], versions)
        before = self.snapshot()
        with closing(ReceiptStore(self.database)) as reopened:
            self.assertEqual(reopened.get_product("A").stock, 8 * len(options))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_saved_names_and_product_versions_remain_immutable(self):
        self.receipts.receive("A", bottles=1, supplier_id=self.a, purchase_total_yen=100)
        original = self.snapshot()
        with closing(SupplierStore(self.database)) as suppliers:
            suppliers.rename_supplier(self.a, "変更後の仕入先")
            self.store().update_product("A", "変更後の商品", 12, 3)
            self.receipts.receive("A", 1, supplier_id=f" {self.a:04d} ", purchase_total_yen=100)
            suppliers.deactivate_supplier(self.a)
        after = self.snapshot()
        self.assertEqual(after["stock_movements"][0], original["stock_movements"][0])
        self.assertEqual(after["receipt_procurement_revisions"][0],
                         original["receipt_procurement_revisions"][0])
        movement = self.connection.execute("SELECT * FROM stock_movements ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((movement["supplier"], movement["case_size_at_receipt"],
                          movement["quantity_delta"], movement["purchase_total_yen"]),
                         ("変更後の仕入先", 12, 12, 100))
        self.assertEqual(movement["product_revision_id"], after["product_revisions"][-1][0])
        self.assertEqual(self.latest(movement["id"])["supplier_name_snapshot"], "変更後の仕入先")
        self.assertEqual(self.receipts.get_product("A").stock, 13)

    def test_invalid_money_is_rejected_without_changes(self):
        for amount in (-1, 10_000_000, MAX_INTEGER, 10**100, 0.0, 1.5, True, False,
                       "0", "100", "", " ", "1.5", b"1", [], {}):
            with self.subTest(amount=repr(amount)):
                self.assert_rejected(lambda: self.receipts.receive(
                    "A", bottles=1, supplier_id=self.a, purchase_total_yen=amount))

    def test_missing_inactive_and_invalid_supplier_ids_are_rejected(self):
        with closing(SupplierStore(self.database)) as suppliers:
            suppliers.deactivate_supplier(self.a)
        for supplier_id in (self.a, 999, MAX_INTEGER, 0, -1, MAX_INTEGER + 1, True, False,
                            1.0, "1.0", "", " ", "-1", "+1", "１", "1 OR 1=1", b"1", [], {}):
            with self.subTest(supplier_id=repr(supplier_id)):
                self.assert_rejected(lambda: self.receipts.receive(
                    "A", bottles=1, supplier_id=supplier_id, purchase_total_yen=100))
        self.assert_rejected(lambda: self.receipts.receive("A", bottles=1, supplier="自由入力"), TypeError)
        self.assertEqual(self.receipts.receive("A", bottles=1, supplier_id=None).stock, 1)

    def test_existing_quantity_product_state_and_stock_limits_are_preserved(self):
        for cases, units in (("", ""), (0, 0), (-1, 0), (0, -1), (1.5, 0), (0, "1.5"),
                               (True, 0), (0, None), ("+1", 0), ("１", 0), (MAX_INTEGER, 0),
                               (0, MAX_INTEGER + 1)):
            with self.subTest(cases=cases, units=units):
                self.assert_rejected(lambda: self.receipts.receive(
                    "A", cases, units, supplier_id=self.a, purchase_total_yen=100))
        self.assert_rejected(lambda: self.receipts.receive("MISSING", bottles=1))
        self.assert_rejected(lambda: self.receipts.receive("A", bottles=1, expected_case_size=12),
                             ConflictError)
        self.assertEqual(self.receipts.receive("A", bottles=MAX_INTEGER, expected_case_size=6).stock,
                         MAX_INTEGER)
        self.assert_rejected(lambda: self.receipts.receive("A", bottles=1))

    def test_supplier_lookup_and_all_writes_are_inside_one_write_transaction(self):
        statements = []
        self.receipts._connection.set_trace_callback(statements.append)
        try:
            self.receipts.receive("A", bottles=1, supplier_id=self.a, purchase_total_yen=100)
        finally:
            self.receipts._connection.set_trace_callback(None)
        positions = [next(index for index, sql in enumerate(statements) if sql.strip().startswith(prefix))
                     for prefix in ("BEGIN IMMEDIATE", "SELECT name FROM suppliers", "UPDATE products",
                                    "INSERT INTO stock_movements", "COMMIT")]
        self.assertEqual(positions, sorted(set(positions)))
        self.assertEqual(sum(sql == "BEGIN IMMEDIATE" for sql in statements), 1)
        self.assertEqual(sum(sql == "COMMIT" for sql in statements), 1)

    def test_write_and_commit_failures_roll_back_stock_history_and_sequences(self):
        connection = self.receipts._connection
        for denied_action, denied_argument in ((sqlite3.SQLITE_UPDATE, "products"),
                                               (sqlite3.SQLITE_INSERT, "stock_movements"),
                                               (sqlite3.SQLITE_INSERT, "receipt_procurement_revisions"),
                                               (sqlite3.SQLITE_TRANSACTION, "COMMIT")):
            denied = []

            def reject(action, argument, *unused):
                if (action, argument) == (denied_action, denied_argument):
                    denied.append(argument)
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            with self.subTest(failure=denied_argument):
                connection.set_authorizer(reject)
                try:
                    self.assert_rejected(lambda: self.receipts.receive(
                        "A", 1, 2, supplier_id=self.a, purchase_total_yen=100), sqlite3.DatabaseError)
                finally:
                    connection.set_authorizer(None)
                self.assertEqual(denied, [denied_argument])
        record = self.receipts._record_movement

        def fail_after_insert(*args, **kwargs):
            record(*args, **kwargs)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM receipt_procurement_revisions").fetchone()[0], 1)
            raise RuntimeError("injected after revision zero")

        with patch.object(self.receipts, "_record_movement", side_effect=fail_after_insert):
            self.assert_rejected(lambda: self.receipts.receive(
                "A", 1, 2, supplier_id=self.a, purchase_total_yen=100), RuntimeError)
        connection.execute("""CREATE TEMP TRIGGER ignore_initial_receipt
            BEFORE INSERT ON receipt_procurement_revisions BEGIN SELECT RAISE(IGNORE); END""")
        try:
            self.assert_rejected(lambda: self.receipts.receive(
                "A", 1, 2, supplier_id=self.a, purchase_total_yen=100), sqlite3.IntegrityError)
        finally:
            connection.execute("DROP TRIGGER ignore_initial_receipt")
        self.assertEqual(self.receipts.receive("A", 1, 2, supplier_id=self.a, purchase_total_yen=100).stock, 8)
        self.assertEqual(self.connection.execute("SELECT id FROM stock_movements").fetchall()[0][0], 1)
        self.assertEqual(self.latest(1)["revision_no"], 0)

    def test_v1_and_other_invalid_databases_are_rejected_before_writable_open(self):
        paths = {name: self.directory / f"{name}.sqlite3"
                 for name in ("v1", "empty", "missing", "unknown", "invalid")}
        with closing(InventoryStore(paths["v1"])) as store:
            store.add_product("A", "商品", 6, 0)
            self.assertEqual(store.receive("A", 1, 2).stock, 8)
            before = paths["v1"].read_bytes()
            with self.assertRaises(TypeError):
                store.receive("A", bottles=1, supplier_id=self.a)
            self.assertEqual(paths["v1"].read_bytes(), before)
        paths["empty"].touch()
        schema.open_database(paths["unknown"]).close()
        with closing(schema._connect(paths["unknown"], "rw")) as connection:
            connection.execute("PRAGMA user_version = 99")
        schema.create_v2_database(paths["invalid"])
        with closing(schema._connect(paths["invalid"], "rw")) as connection:
            connection.execute("DROP TRIGGER stock_movements_procurement_initial")
        for name, path in paths.items():
            with self.subTest(database=name):
                before = path.read_bytes() if path.exists() else None
                with patch("schema._connect", wraps=schema._connect) as connect:
                    with self.assertRaises(sqlite3.Error):
                        ReceiptStore(path)
                self.assertEqual([call.args[1] for call in connect.call_args_list], ["ro"])
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
        with closing(InventoryStore(paths["v1"])) as store:
            self.assertEqual(store.receive("A", bottles=1).stock, 9)
            self.assertEqual(schema.validate_schema(store._connection), 1)

    def test_migrated_database_uses_the_same_receipt_api(self):
        path = self.directory / "migrated.sqlite3"
        with closing(InventoryStore(path)) as store:
            store.add_product("A", "移行商品", 6, 0)
            store.receive("A", bottles=2)
        migrate_v1_to_v2(path, self.directory / "new-migration-backup.sqlite3")
        with closing(SupplierStore(path)) as suppliers:
            supplier = suppliers.add_supplier("移行後仕入先")
        with closing(ReceiptStore(path)) as store:
            original = [tuple(row) for row in store._connection.execute("SELECT * FROM stock_movements")]
            self.assertEqual(store.receive("A", 1, 2, supplier_id=supplier.id, purchase_total_yen=0).stock, 10)
            rows = [tuple(row) for row in store._connection.execute("SELECT * FROM stock_movements ORDER BY id")]
            self.assertEqual(rows[:-1], original)
            self.assertEqual([tuple(row) for row in store._connection.execute("""
                SELECT revision_no, supplier_id, supplier_name_snapshot, purchase_total_yen
                FROM receipt_procurement_revisions ORDER BY receipt_movement_id
            """)], [(0, None, None, None), (0, supplier.id, supplier.name, 0)])
            self.assertEqual(schema.validate_schema(store._connection), 2)

    def test_concurrent_receipts_keep_each_procurement_and_stock(self):
        barrier = Barrier(2)

        def receive(supplier_id, amount):
            with closing(ReceiptStore(self.database)) as store:
                barrier.wait(timeout=5)
                return store.receive("A", bottles=1, supplier_id=supplier_id, purchase_total_yen=amount)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(receive, supplier_id, amount)
                       for supplier_id, amount in ((self.a, 0), (self.b, 9_999_999))]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(sorted(product.stock for product in results), [1, 2])
        self.assertEqual(self.receipts.get_product("A").stock, 2)
        self.assertEqual([tuple(row) for row in self.connection.execute("""
            SELECT revision_no, supplier_id, supplier_name_snapshot, purchase_total_yen
            FROM receipt_procurement_revisions ORDER BY supplier_id
        """)], [(0, self.a, "A商店", 0), (0, self.b, "B商店", 9_999_999)])
