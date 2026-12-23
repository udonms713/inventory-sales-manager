"""Supplier master acceptance using only new, disposable databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from inventory import InventoryStore, ValidationError
from migrate_v1_to_v2 import migrate_v1_to_v2
import schema
from suppliers import Supplier, SupplierStore


WORKSPACE = Path(__file__).resolve().parents[1]


class SupplierStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-suppliers-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "suppliers-v2.sqlite3"
        schema.create_v2_database(self.database)
        self.store = SupplierStore(self.database)
        self.addCleanup(self.store.close)

    def assert_rejected(self, operation):
        before = self.database.read_bytes()
        with self.assertRaisesRegex(ValidationError, "仕入先"):
            operation()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.store._connection.in_transaction)

    def seed_receipt(self, path, supplier):
        with closing(schema._connect(path, "rw")) as connection, connection:
            connection.execute("INSERT INTO products VALUES ('A', '商品', 6, 0, 1)")
            revision = connection.execute("""
                INSERT INTO product_revisions
                    (product_code, operation, business_date, recorded_at, name, case_size, reorder_point)
                VALUES ('A', 'create', '2026-11-11', '2026-11-11T00:00:00Z', '商品', 6, 0)
            """).lastrowid
            return connection.execute("""
                INSERT INTO stock_movements
                    (product_code, product_revision_id, kind, quantity_delta, business_date,
                     recorded_at, receive_cases, receive_bottles, case_size_at_receipt,
                     supplier, purchase_total_yen)
                VALUES ('A', ?, 'receipt', 1, '2026-11-11', '2026-11-11T00:00:00Z', 0, 1, 6, ?, 100)
            """, (revision, supplier)).lastrowid

    def test_add_trims_whitespace_and_preserves_boundaries_and_distinct_names(self):
        self.assertEqual(self.store.list_suppliers(), [])
        names = ("一", "名" * 100, "A商店", "a商店", "Ａ商店", "ｶﾅ", "カナ", "商店'%;--")
        created = [self.store.add_supplier("\t\u3000" + name + "\u00a0\n") for name in names]
        self.assertEqual([item.name for item in created], list(names))
        self.assertEqual(len({item.id for item in created}), len(names))
        self.assertTrue(all(item.id > 0 and item.is_active is True for item in created))
        self.assertEqual(self.store.list_suppliers(), sorted(created, key=lambda item: item.name))
        with closing(SupplierStore(self.database)) as reopened:
            self.assertEqual(reopened.list_suppliers(), self.store.list_suppliers())

    def test_invalid_names_are_rejected_before_writes_on_add_and_rename(self):
        supplier = self.store.add_supplier("元の名前")
        statements = []
        self.store._connection.set_trace_callback(statements.append)
        self.addCleanup(self.store._connection.set_trace_callback, None)
        for name in (None, True, 123, b"bytes", "", " \t\u3000", "名" * 101, "A\0B"):
            with self.subTest(name=repr(name)):
                self.assert_rejected(lambda: self.store.add_supplier(name))
                self.assert_rejected(lambda: self.store.rename_supplier(supplier.id, name))
        self.assertEqual(statements, [])

    def test_duplicate_active_and_inactive_names_are_rejected_on_add_and_rename(self):
        first = self.store.add_supplier("A商店")
        second = self.store.add_supplier("B商店")
        for inactive in (False, True):
            with self.subTest(inactive=inactive):
                if inactive:
                    self.store.deactivate_supplier(first.id)
                self.assert_rejected(lambda: self.store.add_supplier(" A商店 "))
                self.assert_rejected(lambda: self.store.rename_supplier(second.id, "\u3000A商店"))
        self.assertEqual(self.store.list_suppliers(), [second])
        self.assertEqual(len(self.store.list_suppliers(include_inactive=True)), 2)

    def test_rename_and_activation_preserve_id_and_ordered_lists(self):
        last = self.store.add_supplier("Z商店")
        first = self.store.add_supplier("B商店")
        self.assertEqual(self.store.list_suppliers(), [first, last])
        inactive = self.store.deactivate_supplier(f" {last.id:04d} ")
        self.assertEqual(inactive, Supplier(last.id, last.name, False))
        self.assertEqual(self.store.list_suppliers(), [first])
        renamed = self.store.rename_supplier(last.id, "\u3000A商店 \n")
        self.assertEqual(renamed, Supplier(last.id, "A商店", False))
        self.assertEqual(self.store.list_suppliers(include_inactive=True), [renamed, first])
        active = self.store.reactivate_supplier(last.id)
        self.assertEqual(active, Supplier(last.id, "A商店", True))
        self.assertEqual(self.store.list_suppliers(), [active, first])
        self.assertEqual(self.store.rename_supplier(last.id, "名" * 100).name, "名" * 100)
        self.assertEqual(self.store.rename_supplier(last.id, "一").name, "一")

    def test_noop_rename_and_activation_do_not_execute_updates(self):
        supplier = self.store.add_supplier("A商店")
        for inactive in (False, True):
            if inactive:
                supplier = self.store.deactivate_supplier(supplier.id)
            before = self.database.read_bytes()
            changes = self.store._connection.total_changes
            statements = []
            self.store._connection.set_trace_callback(statements.append)
            try:
                self.assertEqual(self.store.rename_supplier(supplier.id, " A商店 "), supplier)
                operation = self.store.deactivate_supplier if inactive else self.store.reactivate_supplier
                self.assertEqual(operation(supplier.id), supplier)
                self.assertEqual(self.store.list_suppliers(include_inactive=True), [supplier])
            finally:
                self.store._connection.set_trace_callback(None)
            self.assertEqual(self.store._connection.total_changes, changes)
            self.assertFalse(any(sql.startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements))
            self.assertEqual(self.database.read_bytes(), before)

    def test_missing_and_invalid_ids_and_list_flags_are_rejected_without_changes(self):
        self.store.add_supplier("保持する名前")
        for supplier_id in (999, 2**63 - 1, 0, -1, True, False, None, 1.0, "1.0", "", "-1", 2**63):
            with self.subTest(supplier_id=supplier_id):
                self.assert_rejected(lambda: self.store.rename_supplier(supplier_id, "変更後"))
                self.assert_rejected(lambda: self.store.deactivate_supplier(supplier_id))
                self.assert_rejected(lambda: self.store.reactivate_supplier(supplier_id))
        for flag in (None, 0, 1, "False"):
            with self.subTest(include_inactive=flag):
                self.assert_rejected(lambda: self.store.list_suppliers(include_inactive=flag))

    def test_failed_commit_rolls_back_writes_and_connection_remains_usable(self):
        active = self.store.add_supplier("有効")
        inactive = self.store.add_supplier("無効")
        self.store.deactivate_supplier(inactive.id)
        denied = []

        def deny_commit(action, argument, *unused):
            if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
                denied.append(argument)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        operations = (
            lambda: self.store.add_supplier("追加失敗"),
            lambda: self.store.rename_supplier(active.id, "改名失敗"),
            lambda: self.store.deactivate_supplier(active.id),
            lambda: self.store.reactivate_supplier(inactive.id),
        )
        for operation in operations:
            before = self.database.read_bytes()
            changes = self.store._connection.total_changes
            self.store._connection.set_authorizer(deny_commit)
            try:
                with self.assertRaises(sqlite3.DatabaseError):
                    operation()
            finally:
                self.store._connection.set_authorizer(None)
            self.assertEqual(self.database.read_bytes(), before)
            self.assertGreater(self.store._connection.total_changes, changes)
            self.assertFalse(self.store._connection.in_transaction)
        self.assertEqual(denied, ["COMMIT"] * 4)
        self.assertEqual(self.store.add_supplier("成功").name, "成功")

    def test_snapshots_and_references_survive_rename_and_deactivation(self):
        supplier = self.store.add_supplier("旧仕入先")
        receipt = self.seed_receipt(self.database, supplier.name)
        with closing(schema._connect(self.database, "rw")) as connection, connection:
            connection.execute("""
                INSERT INTO receipt_procurement_revisions
                    (receipt_movement_id, revision_no, supplier_id, supplier_name_snapshot,
                     purchase_total_yen, reason, business_date, recorded_at)
                VALUES (?, 1, ?, ?, 200, '金額訂正', '2026-11-11', '2026-11-11T01:00:00Z')
            """, (receipt, supplier.id, supplier.name))
        connection = self.store._connection
        revision_query = "SELECT * FROM receipt_procurement_revisions ORDER BY revision_no"
        revisions = connection.execute(revision_query).fetchall()
        movements = connection.execute("SELECT * FROM stock_movements ORDER BY id").fetchall()
        self.assertEqual(len(revisions), 2)
        self.assertEqual([row["supplier_id"] for row in revisions], [supplier.id] * 2)
        self.assertEqual([row["supplier_name_snapshot"] for row in revisions], [supplier.name] * 2)
        self.store.rename_supplier(supplier.id, "新仕入先")
        self.store.deactivate_supplier(supplier.id)
        self.assertEqual(connection.execute(revision_query).fetchall(), revisions)
        self.assertEqual(connection.execute("SELECT * FROM stock_movements ORDER BY id").fetchall(),
                         movements)
        self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.store.list_suppliers(), [])
        self.assertEqual(self.store.list_suppliers(include_inactive=True),
                         [Supplier(supplier.id, "新仕入先", False)])
        before = self.database.read_bytes()
        with self.assertRaises(sqlite3.IntegrityError), connection:
            connection.execute("UPDATE products SET stock = stock + 1 WHERE code = 'A'")
            connection.execute("""
                INSERT INTO stock_movements
                    (product_code, product_revision_id, kind, quantity_delta, business_date,
                     recorded_at, receive_cases, receive_bottles, case_size_at_receipt, supplier)
                SELECT product_code, product_revision_id, kind, quantity_delta, business_date,
                       recorded_at, receive_cases, receive_bottles, case_size_at_receipt, '新仕入先'
                FROM stock_movements WHERE id = ?
            """, (receipt,))
        self.assertEqual(self.database.read_bytes(), before)
        self.store.reactivate_supplier(supplier.id)
        self.assertEqual(connection.execute(revision_query).fetchall(), revisions)

    def test_rejected_databases_are_never_created_migrated_or_opened_for_writes(self):
        v1, empty, unknown, invalid, missing = (
            self.directory / f"{name}.sqlite3" for name in ("v1", "empty", "unknown", "invalid", "missing"))
        schema.open_database(v1).close()
        empty.touch()
        schema.open_database(unknown).close()
        with closing(schema._connect(unknown, "rw")) as connection:
            connection.execute("PRAGMA user_version = 99")
        schema.create_v2_database(invalid)
        with closing(schema._connect(invalid, "rw")) as connection:
            connection.execute("DROP TRIGGER suppliers_no_delete")
        for path in (v1, empty, unknown, invalid, missing):
            with self.subTest(path=path.name):
                before = path.read_bytes() if path.exists() else None
                expected_error = sqlite3.OperationalError if path == missing else schema.SchemaError
                with patch("schema._connect", wraps=schema._connect) as connect:
                    with self.assertRaises(expected_error):
                        SupplierStore(path)
                self.assertEqual([call.args[1] for call in connect.call_args_list], ["ro"])
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
        with closing(InventoryStore(v1)) as store:
            self.assertEqual(schema.validate_schema(store._connection), 1)
            self.assertNotIn("suppliers", {row[1] for row in schema._objects(store._connection)})

    def test_migrated_v2_uses_the_same_api(self):
        migrated = self.directory / "migrated.sqlite3"
        schema.open_database(migrated).close()
        self.seed_receipt(migrated, "旧仕入先")
        migrate_v1_to_v2(migrated, self.directory / "new-v1-backup.sqlite3")
        with closing(SupplierStore(migrated)) as store:
            supplier, = store.list_suppliers()
            self.assertEqual(supplier.name, "旧仕入先")
            store.rename_supplier(supplier.id, "移行後の名前")
            self.assertEqual(store.deactivate_supplier(supplier.id).id, supplier.id)
            self.assertEqual(store.list_suppliers(), [])
            self.assertEqual(store.reactivate_supplier(supplier.id), Supplier(supplier.id, "移行後の名前", True))
            added = store.add_supplier("追加仕入先")
            self.assertNotEqual(added.id, supplier.id)
            self.assertEqual(len(store.list_suppliers(include_inactive=True)), 2)
            row = store._connection.execute(
                "SELECT supplier_id, supplier_name_snapshot FROM receipt_procurement_revisions").fetchone()
            self.assertEqual(tuple(row), (supplier.id, "旧仕入先"))

    def test_concurrent_duplicate_registration_commits_only_one_supplier(self):
        barrier = Barrier(2)

        def register(name):
            with closing(SupplierStore(self.database)) as store:
                barrier.wait(timeout=5)
                try:
                    return store.add_supplier(name)
                except ValidationError:
                    return "重複拒否"

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(register, name) for name in ("同じ名前", " 同じ名前 ")]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(results.count("重複拒否"), 1)
        self.assertEqual([item for item in results if isinstance(item, Supplier)],
                         self.store.list_suppliers())
        self.assertEqual([item.name for item in self.store.list_suppliers()], ["同じ名前"])
        self.assertEqual(self.store._connection.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'suppliers'").fetchone()[0], 1)
