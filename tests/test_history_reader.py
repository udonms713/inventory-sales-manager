"""History-only connections and cancellation source metadata, using temporary DBs."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from inventory import HistoryReader, InventoryStore, MigrationRequiredError
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class HistoryReaderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-history-reader-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "history-only.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("A", "旧商品名", 6, 5)
        self.store.receive("A", 1, 2)
        self.receipt_id = self.store.list_stock_history().items[0].id
        self.store.ship("A", 2)
        self.shipment_id = self.store.list_stock_history().items[0].id
        self.store.update_product("A", "現在の商品名", 12, 3)
        self.reader = self.store.open_history_reader()
        self.addCleanup(self.reader.close)

    def test_reader_uses_distinct_connection_and_only_opens_readonly(self):
        self.assertIsNot(self.reader._connection, self.store._connection)
        with patch("schema._connect", wraps=schema._connect) as connect:
            reader = self.store.open_history_reader()
            reader.close()
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(connect.call_args.args[1], "ro")

    def test_reader_has_no_product_or_stock_mutation_api(self):
        for name in ("add_product", "update_product", "receive", "ship", "adjust_stock",
                     "cancel_receipt", "cancel_shipment", "_record_movement"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(self.reader, name))

    def test_sqlite_rejects_writes_even_if_query_only_is_disabled(self):
        before = self.database.read_bytes()
        connection = self.reader._connection
        connection.execute("PRAGMA query_only = OFF")
        for statement in (
            "UPDATE products SET stock = stock + 1 WHERE code = 'A'",
            "INSERT INTO products VALUES ('B', '不正書込', 1, 0, 0)",
            "DELETE FROM products WHERE code = 'A'",
            "CREATE TABLE should_not_exist (id INTEGER)",
            "PRAGMA user_version = 2",
        ):
            with self.subTest(statement=statement):
                try:
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        connection.execute(statement)
                    self.assertEqual(caught.exception.sqlite_errorcode & 255, sqlite3.SQLITE_READONLY)
                finally:
                    connection.rollback()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.store.get_product("A").stock, 6)

    def test_all_history_reads_preserve_file_schema_and_version(self):
        before = self.database.read_bytes()
        products = self.reader.list_product_history("A")
        stock = self.reader.list_stock_history(product_code="A")
        for item in products.items:
            self.assertEqual(self.reader.get_product_history(item.id), item)
        for item in stock.items:
            self.assertEqual(self.reader.get_stock_history(item.id).name, item.name)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.reader._connection.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_reader_returns_historical_names_and_matches_existing_query_api(self):
        self.assertEqual(self.reader.list_product_history(), self.store.list_product_history())
        self.assertEqual(self.reader.list_stock_history(), self.store.list_stock_history())
        self.assertEqual(self.reader.get_stock_history(self.receipt_id).name, "旧商品名")
        self.assertEqual(self.reader.get_stock_history(self.shipment_id).name, "旧商品名")
        self.assertEqual(self.reader.get_stock_history(self.shipment_id).stock_before, 8)
        self.assertEqual(self.reader.get_stock_history(self.shipment_id).stock_after, 6)

    def test_reader_observes_new_committed_rows_without_reopening(self):
        previous = self.reader.list_stock_history().items[0].id
        self.store.receive("A", 0, 1)
        self.assertGreater(self.reader.list_stock_history().items[0].id, previous)
        self.assertEqual(self.reader.list_stock_history().items[0].name, "現在の商品名")

    def test_reversal_source_kind_in_list_and_detail(self):
        self.store.cancel_shipment(self.shipment_id)
        self.store.cancel_receipt(self.receipt_id)
        movements = self.reader.list_stock_history().items
        reversals = {item.reversal_of_id: item for item in movements if item.kind == "reversal"}
        self.assertEqual(reversals[self.receipt_id].reversal_of_kind, "receipt")
        self.assertEqual(reversals[self.shipment_id].reversal_of_kind, "shipment")
        for item in reversals.values():
            self.assertEqual(self.reader.get_stock_history(item.id).reversal_of_kind,
                             item.reversal_of_kind)
        for item in movements:
            if item.kind != "reversal":
                self.assertIsNone(item.reversal_of_kind)

    def test_originals_keep_cancellation_links(self):
        self.store.cancel_shipment(self.shipment_id)
        original = self.reader.get_stock_history(self.shipment_id)
        self.assertTrue(original.is_cancelled)
        self.assertEqual(self.reader.get_stock_history(original.reversal_id).reversal_of_id,
                         original.id)

    def test_list_never_computes_stock_balances(self):
        statements = []
        self.reader._connection.set_trace_callback(statements.append)
        try:
            self.reader.list_stock_history()
        finally:
            self.reader._connection.set_trace_callback(None)
        self.assertEqual(len(statements), 1)
        self.assertNotIn("SELECT quantity_delta FROM", statements[0])

    def test_reader_rejects_missing_file_without_creating_it(self):
        path = self.database.with_name("missing.sqlite3")
        with self.assertRaises(sqlite3.Error):
            HistoryReader(path)
        self.assertFalse(path.exists())

    def test_reader_rejects_empty_file_without_initializing_it(self):
        path = self.database.with_name("empty.sqlite3")
        path.touch()
        before = path.read_bytes()
        with self.assertRaises(schema.SchemaError):
            HistoryReader(path)
        self.assertEqual(path.read_bytes(), before)

    def test_reader_rejects_legacy_file_without_migrating_it(self):
        path = self.database.with_name("legacy.sqlite3")
        with sqlite3.connect(path) as connection:
            connection.execute(schema.PRODUCTS_SQL)
        connection.close()
        before = path.read_bytes()
        with self.assertRaises(MigrationRequiredError):
            HistoryReader(path)
        self.assertEqual(path.read_bytes(), before)

    def test_reader_rejects_unsupported_version_without_mutation(self):
        path = self.database.with_name("unsupported.sqlite3")
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA user_version = 9")
        connection.close()
        before = path.read_bytes()
        with self.assertRaises(schema.UnsupportedSchemaError):
            HistoryReader(path)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
