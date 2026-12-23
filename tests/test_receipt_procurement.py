"""Procurement API acceptance using only newly created disposable databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
import sqlite3
from threading import Barrier, Event
from unittest.mock import patch

from inventory import ConflictError, InitialProduct, InventoryStore, MAX_INTEGER, ValidationError
from migrate_v1_to_v2 import migrate_v1_to_v2
from procurement_schema import _LINE_BREAKS
from receipts import ProcurementRevision, ReceiptProcurementReader, ReceiptStore
import schema
from suppliers import SupplierStore
from tests.test_schema_v2 import ProcurementFixture


class ReceiptProcurementTests(ProcurementFixture):
    def setUp(self):
        super().setUp()
        self.receipts = ReceiptStore(self.database)
        self.addCleanup(self.receipts.close)
        self.reader = ReceiptProcurementReader(self.database)
        self.addCleanup(self.reader.close)

    def receipt(self, **fields):
        self.receipts.receive("A", 1, 2, **fields)
        return self.connection.execute("SELECT max(id) FROM stock_movements").fetchone()[0]

    def assert_rejected(self, operation, error=ValidationError, message=None):
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        with self.assertRaises(error) as caught:
            operation()
        if message is not None:
            self.assertIn(message, str(caught.exception))
        self.assertFalse(self.receipts._connection.in_transaction)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def assert_ledger_unchanged(self, before):
        after = self.snapshot()
        for table in before.keys() - {"receipt_procurement_revisions"}:
            self.assertEqual(after[table], before[table], table)

    def test_revision_zero_current_and_history_use_saved_values(self):
        timestamps = ("2026-11-12", "2026-11-11T15:01:02.123456Z")
        for fields in ({}, {"supplier_id": self.a}, {"purchase_total_yen": 0},
                       {"supplier_id": self.b, "purchase_total_yen": 9_999_999}):
            with self.subTest(fields=fields), patch("schema.current_timestamps", return_value=timestamps):
                receipt = self.receipt(**fields)
                supplier = fields.get("supplier_id")
                expected = ProcurementRevision(
                    receipt, 0, supplier, {None: None, self.a: "A商店", self.b: "B商店"}[supplier],
                    fields.get("purchase_total_yen"), None, *timestamps)
                self.assertEqual(self.reader.get_procurement(f" {receipt:04d} "), expected)
                self.assertEqual(self.reader.list_procurement_history(receipt), [expected])
                self.assertEqual(asdict(expected), self.latest(receipt))

    def test_reader_opens_only_read_only_and_does_not_change_data(self):
        receipt = self.receipt()
        before = self.snapshot()
        before_bytes = self.database.read_bytes()
        with patch("schema._connect", wraps=schema._connect) as connect:
            reader = ReceiptProcurementReader(self.database)
        with closing(reader):
            self.assertEqual([call.args[1] for call in connect.call_args_list], ["ro"])
            statements = []
            reader._connection.set_trace_callback(statements.append)
            reader.get_procurement(receipt)
            reader.list_procurement_history(receipt)
            self.assertTrue(statements)
            self.assertTrue(all(sql.strip().startswith("SELECT") for sql in statements))
            with self.assertRaises(sqlite3.OperationalError), reader._connection:
                reader._connection.execute("UPDATE suppliers SET name = name")
            self.assertFalse(reader._connection.in_transaction)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_independent_and_combined_corrections_keep_order_and_original_ledger(self):
        receipt = self.receipt()
        before = self.snapshot()
        initial = self.reader.get_procurement(receipt)
        first = self.receipts.revise_procurement(receipt, expected_revision_no=0, supplier_id=self.a)
        second = self.receipts.revise_procurement(receipt, expected_revision_no=1, purchase_total_yen=0)
        timestamps = ("2026-11-13", "2026-11-12T15:00:01.000001Z")
        with patch("schema.current_timestamps", return_value=timestamps):
            third = self.receipts.revise_procurement(
                receipt, expected_revision_no=2, supplier_id=self.b, purchase_total_yen=123,
                reason=" \u3000両項目を確認して訂正\t ")
        self.assertEqual((first.supplier_id, first.supplier_name_snapshot, first.purchase_total_yen),
                         (self.a, "A商店", None))
        self.assertEqual((second.supplier_id, second.purchase_total_yen), (self.a, 0))
        self.assertEqual(third, ProcurementRevision(
            receipt, 3, self.b, "B商店", 123, "両項目を確認して訂正", *timestamps))
        self.assertEqual(self.reader.get_procurement(receipt), third)
        self.assertEqual(self.reader.list_procurement_history(receipt), [initial, first, second, third])
        self.assertEqual(self.snapshot()["receipt_procurement_revisions"][:1],
                         before["receipt_procurement_revisions"])
        self.assert_ledger_unchanged(before)
        with closing(ReceiptProcurementReader(self.database)) as reopened:
            self.assertEqual(reopened.get_procurement(receipt), third)

    def test_first_input_reason_is_optional_for_each_field(self):
        for initial, changes in (({}, {"supplier_id": self.a, "purchase_total_yen": 0}),
                                 ({"supplier_id": self.a}, {"purchase_total_yen": 100}),
                                 ({"purchase_total_yen": 100}, {"supplier_id": self.a})):
            with self.subTest(initial=initial):
                receipt = self.receipt(**initial)
                result = self.receipts.revise_procurement(receipt, expected_revision_no=0,
                                                         reason=" \t\u3000 ", **changes)
                self.assertEqual((result.revision_no, result.supplier_id, result.purchase_total_yen,
                                  result.reason), (1, self.a, changes.get("purchase_total_yen", 100), None))
        receipt = self.receipt()
        result = self.receipts.revise_procurement(receipt, expected_revision_no=0,
                                                 purchase_total_yen=1, reason=" 後日確認 ")
        self.assertEqual(result.reason, "後日確認")

    def test_change_clear_and_reentry_require_reason_including_revision_zero_input(self):
        for field, original, changed in (("supplier_id", self.a, self.b),
                                          ("purchase_total_yen", 0, 1)):
            with self.subTest(field=field):
                receipt = self.receipt(**{field: original})
                for version, value in enumerate((changed, None, original)):
                    for reason in (None, "", " \t\u3000 "):
                        self.assert_rejected(lambda: self.receipts.revise_procurement(
                            receipt, expected_revision_no=version, reason=reason, **{field: value}),
                            message="procurement correction requires a reason")
                    result = self.receipts.revise_procurement(
                        receipt, expected_revision_no=version, reason="確認して訂正", **{field: value})
                    self.assertEqual((result.revision_no, getattr(result, field)), (version + 1, value))

    def test_one_changed_field_requiring_reason_is_enough(self):
        for initial, changes in (({"supplier_id": self.a},
                                  {"supplier_id": self.b, "purchase_total_yen": 100}),
                                 ({"purchase_total_yen": 0},
                                  {"supplier_id": self.a, "purchase_total_yen": 100})):
            with self.subTest(initial=initial):
                receipt = self.receipt(**initial)
                self.assert_rejected(lambda: self.receipts.revise_procurement(
                    receipt, expected_revision_no=0, **changes),
                    message="procurement correction requires a reason")
                result = self.receipts.revise_procurement(
                    receipt, expected_revision_no=0, reason="訂正", **changes)
                self.assertEqual((result.supplier_id, result.purchase_total_yen),
                                 (changes["supplier_id"], 100))

    def test_money_types_boundaries_and_null_are_preserved_without_multiplication(self):
        receipt = self.receipt()
        for value in (-1, 10_000_000, MAX_INTEGER, 10**100, 0.0, 1.5, True, False,
                      "0", "100", "", " ", b"1", [], {}):
            with self.subTest(value=repr(value)):
                self.assert_rejected(lambda: self.receipts.revise_procurement(
                    receipt, expected_revision_no=0, purchase_total_yen=value))
        for version, value in enumerate((0, 9_999_999, None)):
            result = self.receipts.revise_procurement(receipt, expected_revision_no=version,
                                                     purchase_total_yen=value, reason="金額確認")
            self.assertEqual(result.purchase_total_yen, value)
        self.assertEqual([row.purchase_total_yen for row in self.reader.list_procurement_history(receipt)],
                         [None, 0, 9_999_999, None])
        self.assertEqual(self.receipts.get_product("A").stock, 8)

    def test_missing_inactive_and_invalid_new_suppliers_are_rejected(self):
        receipt = self.receipt()
        with closing(SupplierStore(self.database)) as suppliers:
            suppliers.deactivate_supplier(self.a)
        for value in (self.a, 999, MAX_INTEGER, 0, -1, MAX_INTEGER + 1, True, False,
                      1.0, "1.0", "", " ", "+1", "-1", "１", b"1", [], {}):
            with self.subTest(value=repr(value)):
                self.assert_rejected(lambda: self.receipts.revise_procurement(
                    receipt, expected_revision_no=0, supplier_id=value), message="仕入先")
        result = self.receipts.revise_procurement(receipt, expected_revision_no=0,
                                                 supplier_id=f" {self.b:04d} ")
        self.assertEqual((result.supplier_id, result.supplier_name_snapshot), (self.b, "B商店"))

    def test_reason_trimming_boundaries_types_and_all_database_line_breaks(self):
        receipt = self.receipt(purchase_total_yen=0)
        invalid = [None, "", " \t\u3000 ", "理" * 201, "a\0b", b"bytes", 1, True, [], {}]
        for code in _LINE_BREAKS:
            invalid.extend(("前" + chr(code) + "後", chr(code) + "理由", "理由" + chr(code)))
        for reason in invalid:
            with self.subTest(reason=repr(reason)):
                self.assert_rejected(lambda: self.receipts.revise_procurement(
                    receipt, expected_revision_no=0, purchase_total_yen=1, reason=reason))
        for version, reason in enumerate(("一", "理" * 200)):
            result = self.receipts.revise_procurement(receipt, expected_revision_no=version,
                                                     purchase_total_yen=version + 1,
                                                     reason=" \t\u3000" + reason + "\u00a0 ")
            self.assertEqual(result.reason, reason)

    def test_same_values_omitted_fields_and_reason_only_do_not_append(self):
        for fields in ({}, {"supplier_id": self.a, "purchase_total_yen": 0}):
            with self.subTest(fields=fields):
                receipt = self.receipt(**fields)
                current = self.reader.get_procurement(receipt)
                before = self.snapshot()
                before_bytes = self.database.read_bytes()
                with patch("schema.current_timestamps", side_effect=AssertionError("no new revision")):
                    for changes in ({}, fields, {**fields, "reason": "理由だけ"}):
                        self.assertEqual(self.receipts.revise_procurement(
                            receipt, expected_revision_no=0, **changes), current)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.database.read_bytes(), before_bytes)

    def test_renamed_inactive_supplier_keeps_snapshot_until_id_changes(self):
        receipt = self.receipt(supplier_id=self.a, purchase_total_yen=0)
        initial = self.reader.get_procurement(receipt)
        with closing(SupplierStore(self.database)) as suppliers:
            suppliers.rename_supplier(self.a, "改名A")
            suppliers.deactivate_supplier(self.a)
            suppliers.rename_supplier(self.b, "改名B")
        before = self.snapshot()
        self.assertEqual(self.receipts.revise_procurement(
            receipt, expected_revision_no=0, supplier_id=self.a, reason="名称だけ"), initial)
        first = self.receipts.revise_procurement(receipt, expected_revision_no=0,
                                                 purchase_total_yen=100, reason="金額確認")
        second = self.receipts.revise_procurement(receipt, expected_revision_no=1,
                                                  supplier_id=self.a, purchase_total_yen=101,
                                                  reason="再確認")
        third = self.receipts.revise_procurement(receipt, expected_revision_no=2,
                                                 supplier_id=self.b, reason="仕入先変更")
        self.assertEqual([row.supplier_name_snapshot for row in (initial, first, second, third)],
                         ["A商店", "A商店", "A商店", "改名B"])
        self.assertEqual(self.reader.list_procurement_history(receipt), [initial, first, second, third])
        self.assert_ledger_unchanged(before)

    def test_cancelled_receipt_remains_readable_but_cannot_be_revised_even_for_noop(self):
        receipt = self.receipt(supplier_id=self.a, purchase_total_yen=0)
        revised = self.receipts.revise_procurement(receipt, expected_revision_no=0,
                                                   purchase_total_yen=100, reason="金額確認")
        history = self.reader.list_procurement_history(receipt)
        self.store().cancel_receipt(receipt)
        before = self.snapshot()
        self.assertEqual(self.reader.get_procurement(receipt), revised)
        self.assertEqual(self.reader.list_procurement_history(receipt), history)
        for changes in ({}, {"purchase_total_yen": 101, "reason": "訂正"}):
            self.assert_rejected(lambda: self.receipts.revise_procurement(
                receipt, expected_revision_no=1, **changes), message="取消済み")
        self.assertEqual(self.snapshot(), before)

    def test_missing_nonreceipt_invalid_ids_and_invalid_versions_are_rejected(self):
        receipt = self.receipt()
        store = self.store()
        store.ship("A", 1)
        shipment = self.connection.execute("SELECT max(id) FROM stock_movements").fetchone()[0]
        store.cancel_shipment(shipment)
        store.adjust_stock("A", 1, "INVENTORY_COUNT")
        store.import_products([InitialProduct(2, "B", "別商品", 1, 0, 0)])
        targets = [row[0] for row in self.connection.execute(
            "SELECT id FROM stock_movements WHERE kind != 'receipt'")]
        targets.extend((999, 0, -1, MAX_INTEGER + 1, True, False, 1.0, "", " ", "1.0", "１", [], {}))
        for target in targets:
            with self.subTest(target=repr(target)):
                for operation in (self.reader.get_procurement, self.reader.list_procurement_history):
                    self.assert_rejected(lambda: operation(target))
                self.assert_rejected(lambda: self.receipts.revise_procurement(
                    target, expected_revision_no=0, purchase_total_yen=1))
        for version in (-1, MAX_INTEGER + 1, True, False, 0.0, None, "", "0.0", [], {}):
            with self.subTest(version=repr(version)):
                self.assert_rejected(lambda: self.receipts.revise_procurement(
                    receipt, expected_revision_no=version, purchase_total_yen=1))
        self.assert_rejected(lambda: self.receipts.revise_procurement(receipt), TypeError)

    def test_stale_versions_replays_and_aba_are_conflicts_even_for_same_values(self):
        receipt = self.receipt()
        self.receipts.revise_procurement(receipt, expected_revision_no=0, purchase_total_yen=100)
        for changes in ({}, {"purchase_total_yen": 100}, {"supplier_id": self.a}):
            self.assert_rejected(lambda: self.receipts.revise_procurement(
                receipt, expected_revision_no=0, **changes), ConflictError, "最新の版")
        self.receipts.revise_procurement(receipt, expected_revision_no=1,
                                         purchase_total_yen=None, reason="解除")
        self.assert_rejected(lambda: self.receipts.revise_procurement(
            receipt, expected_revision_no=0, purchase_total_yen=None), ConflictError)
        self.assert_rejected(lambda: self.receipts.revise_procurement(
            receipt, expected_revision_no=3), ConflictError)
        current = self.reader.get_procurement(receipt)
        self.assertEqual(self.receipts.revise_procurement(
            receipt, expected_revision_no=2, purchase_total_yen=None), current)
        self.assertEqual(len(self.reader.list_procurement_history(receipt)), 3)

    def test_target_latest_supplier_and_insert_are_checked_in_one_write_transaction(self):
        receipt = self.receipt()
        statements = []
        self.receipts._connection.set_trace_callback(statements.append)
        try:
            self.receipts.revise_procurement(receipt, expected_revision_no=0, supplier_id=self.a)
        finally:
            self.receipts._connection.set_trace_callback(None)
        prefixes = ("BEGIN IMMEDIATE", "SELECT kind", "SELECT * FROM receipt_procurement_revisions",
                    "SELECT name FROM suppliers", "INSERT INTO receipt_procurement_revisions", "COMMIT")
        positions = [next(i for i, sql in enumerate(statements) if sql.strip().startswith(prefix))
                     for prefix in prefixes]
        self.assertEqual(positions, sorted(set(positions)))
        self.assertEqual(sum(sql == "BEGIN IMMEDIATE" for sql in statements), 1)
        self.assertEqual(sum(sql == "COMMIT" for sql in statements), 1)
        self.assertFalse(any(sql.strip().startswith(("UPDATE", "DELETE")) for sql in statements))

    def test_simultaneous_corrections_have_one_winner_and_one_conflict(self):
        receipt = self.receipt()
        before = self.snapshot()
        barrier = Barrier(2)

        def revise(amount):
            with closing(ReceiptStore(self.database)) as store:
                barrier.wait(timeout=5)
                try:
                    return store.revise_procurement(receipt, expected_revision_no=0,
                                                    purchase_total_yen=amount)
                except ConflictError as exc:
                    return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(revise, amount) for amount in (100, 200)]
            results = [future.result(timeout=10) for future in futures]
        winners = [result for result in results if isinstance(result, ProcurementRevision)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(sum(isinstance(result, ConflictError) for result in results), 1)
        self.assertEqual(self.reader.get_procurement(receipt), winners[0])
        self.assertIn(winners[0].purchase_total_yen, (100, 200))
        self.assertEqual([row.revision_no for row in self.reader.list_procurement_history(receipt)], [0, 1])
        self.assert_ledger_unchanged(before)

    def test_correction_and_cancellation_are_serialized_in_both_orders(self):
        for first_operation in ("correction", "cancellation"):
            with self.subTest(first=first_operation):
                receipt = self.receipt()
                before = self.snapshot()
                stock = self.receipts.get_product("A").stock
                locked, second_started, release = Event(), Event(), Event()

                def pause_after_read(original, *args):
                    result = original(*args)
                    locked.set()
                    if not release.wait(timeout=10):
                        raise AssertionError("write lock was not released by the test")
                    return result

                def correct(pause):
                    with closing(ReceiptStore(self.database)) as store:
                        def save():
                            try:
                                return store.revise_procurement(receipt, expected_revision_no=0,
                                                                purchase_total_yen=100)
                            except ValidationError as exc:
                                return exc
                        if pause:
                            original = store._get_procurement
                            with patch.object(store, "_get_procurement",
                                              side_effect=lambda *args: pause_after_read(original, *args)):
                                return save()
                        second_started.set()
                        return save()

                def cancel(pause):
                    # Match the existing v2 tests: substitute only the v1 opener,
                    # and exercise the unchanged cancellation API on a new connection.
                    with closing(schema._connect(self.database, "rw")) as connection:
                        with patch("schema.open_database", return_value=connection):
                            store = InventoryStore(self.database)
                        if pause:
                            original = store._cancellation_target
                            with patch.object(store, "_cancellation_target",
                                              side_effect=lambda *args: pause_after_read(original, *args)):
                                return store.cancel_receipt(receipt)
                        second_started.set()
                        return store.cancel_receipt(receipt)

                first, second = (correct, cancel) if first_operation == "correction" else (cancel, correct)
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first_future = executor.submit(first, True)
                    try:
                        self.assertTrue(locked.wait(timeout=5))
                        second_future = executor.submit(second, False)
                        self.assertTrue(second_started.wait(timeout=5))
                    finally:
                        release.set()
                    first_result = first_future.result(timeout=10)
                    second_result = second_future.result(timeout=10)
                correction = first_result if first_operation == "correction" else second_result
                if first_operation == "correction":
                    self.assertIsInstance(correction, ProcurementRevision)
                    self.assertEqual((correction.revision_no, correction.purchase_total_yen), (1, 100))
                else:
                    self.assertIsInstance(correction, ValidationError)
                    self.assertIn("取消済み", str(correction))
                self.assertEqual(self.receipts.get_product("A").stock, stock - 8)
                after = self.snapshot()
                self.assertEqual(after["stock_movements"][:-1], before["stock_movements"])
                self.assertEqual(after["product_revisions"], before["product_revisions"])
                reversal = self.connection.execute(
                    "SELECT kind, quantity_delta, reversal_of_id FROM stock_movements ORDER BY id DESC LIMIT 1"
                ).fetchone()
                self.assertEqual(tuple(reversal), ("reversal", -8, receipt))
                history = self.reader.list_procurement_history(receipt)
                self.assertEqual([row.revision_no for row in history],
                                 [0, 1] if first_operation == "correction" else [0])
                self.assertEqual(self.reader.get_procurement(receipt), history[-1])
                self.assert_rejected(lambda: self.receipts.revise_procurement(
                    receipt, expected_revision_no=history[-1].revision_no, purchase_total_yen=200,
                    reason="取消後"), message="取消済み")

    def test_insert_commit_and_post_insert_failures_roll_back_all_data(self):
        receipt = self.receipt(supplier_id=self.a, purchase_total_yen=100)
        before = self.snapshot()
        connection = self.receipts._connection
        for denied_action, denied_argument in ((sqlite3.SQLITE_INSERT, "receipt_procurement_revisions"),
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
                    self.assert_rejected(lambda: self.receipts.revise_procurement(
                        receipt, expected_revision_no=0, purchase_total_yen=200,
                        reason="金額確認"), sqlite3.DatabaseError)
                finally:
                    connection.set_authorizer(None)
                self.assertEqual(denied, [denied_argument])
        original = self.receipts._get_procurement

        def fail_after_insert(*args):
            result = original(*args)
            if result.revision_no == 1:
                self.assertEqual(connection.execute(
                    "SELECT count(*) FROM receipt_procurement_revisions").fetchone()[0], 2)
                raise RuntimeError("injected after procurement insert")
            return result

        with patch.object(self.receipts, "_get_procurement", side_effect=fail_after_insert):
            self.assert_rejected(lambda: self.receipts.revise_procurement(
                receipt, expected_revision_no=0, purchase_total_yen=200, reason="金額確認"), RuntimeError)
        self.assertEqual(self.snapshot(), before)
        result = self.receipts.revise_procurement(receipt, expected_revision_no=0,
                                                 purchase_total_yen=200, reason="金額確認")
        self.assertEqual(result.revision_no, 1)
        self.assert_ledger_unchanged(before)
        self.assertEqual(self.connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_reader_and_writer_reject_v1_and_invalid_databases_without_changes(self):
        paths = {name: self.directory / f"{name}.sqlite3"
                 for name in ("v1", "empty", "missing", "unknown", "invalid")}
        with closing(InventoryStore(paths["v1"])) as store:
            store.add_product("A", "v1商品", 6, 0)
            self.assertEqual(store.receive("A", 1, 2).stock, 8)
        paths["empty"].touch()
        schema.open_database(paths["unknown"]).close()
        with closing(schema._connect(paths["unknown"], "rw")) as connection:
            connection.execute("PRAGMA user_version = 99")
        schema.create_v2_database(paths["invalid"])
        with closing(schema._connect(paths["invalid"], "rw")) as connection:
            connection.execute("DROP TRIGGER receipt_procurement_guard_insert")
        for name, path in paths.items():
            for opener in (ReceiptProcurementReader, ReceiptStore):
                with self.subTest(database=name, opener=opener.__name__):
                    before = path.read_bytes() if path.exists() else None
                    with patch("schema._connect", wraps=schema._connect) as connect:
                        with self.assertRaises(sqlite3.Error):
                            opener(path)
                    self.assertEqual([call.args[1] for call in connect.call_args_list], ["ro"])
                    self.assertEqual(path.read_bytes() if path.exists() else None, before)
        with closing(InventoryStore(paths["v1"])) as store:
            self.assertEqual(store.receive("A", bottles=1).stock, 9)
            self.assertEqual(schema.validate_schema(store._connection), 1)

    def test_migrated_v2_supports_reads_and_corrections_without_changing_originals(self):
        path = self.directory / "migrated.sqlite3"
        with closing(InventoryStore(path)) as store:
            store.add_product("A", "移行商品", 6, 0)
            store.receive("A", 1, 2)
        migrate_v1_to_v2(path, self.directory / "new-migration-backup.sqlite3")
        with closing(SupplierStore(path)) as suppliers:
            supplier = suppliers.add_supplier("移行後仕入先")
        with closing(ReceiptStore(path)) as store, closing(ReceiptProcurementReader(path)) as reader:
            tables = ("products", "product_revisions", "stock_movements", "sqlite_sequence")
            before = {table: [tuple(row) for row in store._connection.execute(f"SELECT * FROM {table}")]
                      for table in tables}
            initial = reader.get_procurement(1)
            self.assertEqual((initial.revision_no, initial.supplier_id, initial.purchase_total_yen),
                             (0, None, None))
            revised = store.revise_procurement(1, expected_revision_no=0,
                                               supplier_id=supplier.id, purchase_total_yen=0)
            self.assertEqual((revised.supplier_id, revised.supplier_name_snapshot, revised.purchase_total_yen),
                             (supplier.id, supplier.name, 0))
            self.assertEqual(reader.get_procurement(1), revised)
            self.assertEqual(reader.list_procurement_history(1), [initial, revised])
            after = {table: [tuple(row) for row in store._connection.execute(f"SELECT * FROM {table}")]
                     for table in tables}
            self.assertEqual(after, before)
            self.assertEqual(schema.validate_schema(store._connection), 2)
