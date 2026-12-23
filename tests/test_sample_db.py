"""Sample creation is tested exclusively against explicit temporary paths."""

from datetime import datetime
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from generate_sample_db import generate_sample_db, main
from inventory import ADJUSTMENT_REASONS, InventoryStore, validate_new_product_code
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class SampleDatabaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-sample-db-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "sample.sqlite3"

    def generate_and_open(self):
        self.assertEqual(generate_sample_db(self.database), self.database.resolve())
        store = InventoryStore(self.database)
        self.addCleanup(store.close)
        return store

    def test_generation_uses_new_initializer_and_never_migrates(self):
        original_initializer = schema._initialize_empty
        with patch("schema._initialize_empty", wraps=original_initializer) as initialize, \
                patch("schema.migrate_database") as migrate:
            store = self.generate_and_open()
        initialize.assert_called_once()
        migrate.assert_not_called()
        self.assertEqual(store._connection.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(store._connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(store._connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_products_history_volume_and_balances_are_consistent(self):
        store = self.generate_and_open()
        products = store.list_products()
        movements = store.list_stock_history(limit=200).items
        self.assertEqual(len(products), 4)
        self.assertEqual(len(movements), 139)
        self.assertEqual(len(store.list_product_history(limit=200).items), 110)
        for product in products:
            self.assertEqual(validate_new_product_code(product.code), product.code)
            rows = [row for row in movements if row.product_code == product.code]
            self.assertEqual(sum(row.quantity_delta for row in rows), product.stock)
            running = 0
            for row in reversed(rows):
                detail = store.get_stock_history(row.id)
                self.assertEqual(detail.stock_before, running)
                running += row.quantity_delta
                self.assertEqual(detail.stock_after, running)
                self.assertGreaterEqual(running, 0)

    def test_all_kinds_reasons_and_both_cancellations_exist(self):
        store = self.generate_and_open()
        movements = store.list_stock_history(limit=200).items
        self.assertEqual({row.kind for row in movements},
                         {"opening", "receipt", "shipment", "adjustment", "reversal"})
        self.assertEqual({row.reason for row in movements if row.kind == "adjustment"},
                         set(ADJUSTMENT_REASONS))
        reversals = [row for row in movements if row.kind == "reversal"]
        self.assertEqual(len(reversals), 2)
        originals = [store.get_stock_history(row.reversal_of_id) for row in reversals]
        self.assertEqual({row.kind for row in originals}, {"receipt", "shipment"})
        for reversal, original in zip(reversals, originals):
            self.assertTrue(original.is_cancelled)
            self.assertEqual(original.reversal_id, reversal.id)
            self.assertEqual(original.quantity_delta, -reversal.quantity_delta)
            self.assertEqual(original.product_code, reversal.product_code)

    def test_old_names_case_sizes_and_empty_filters_are_available(self):
        store = self.generate_and_open()
        movements = store.list_stock_history(product_code="SCLIP", limit=200).items
        self.assertEqual({row.name for row in movements}, {"旧名テープ", "定番テープ（現行名）"})
        self.assertEqual({row.case_size_at_receipt for row in movements if row.kind == "receipt"},
                         {6, 12})
        self.assertEqual(store.get_product("SCLIP").name, "定番テープ（現行名）")
        self.assertEqual(store.list_stock_history(product_code="SEMPTY").items, ())
        self.assertEqual(store.list_product_history("DOES-NOT-EXIST").items, ())
        self.assertEqual(store.list_stock_history(date_start="2026-12-01").items, ())

    def test_utc_dates_include_jst_date_rollover_and_consistent_business_date(self):
        store = self.generate_and_open()
        histories = store.list_product_history(limit=200).items
        movements = store.list_stock_history(limit=200).items
        rollover = []
        for record in (*histories, *movements):
            instant = datetime.fromisoformat(record.recorded_at.replace("Z", "+00:00"))
            jst_date = instant.astimezone(schema.JST).date().isoformat()
            self.assertEqual(record.business_date, jst_date)
            if instant.date().isoformat() != jst_date:
                rollover.append(record)
        self.assertTrue(rollover)
        first = histories[-1]
        self.assertEqual(first.recorded_at, "2026-10-01T15:30:00Z")
        self.assertEqual(first.business_date, "2026-10-02")

    def test_existing_destination_is_refused_before_connecting_and_not_modified(self):
        self.database.write_bytes(b"existing unrelated file")
        with patch("generate_sample_db.InventoryStore") as store:
            with self.assertRaises(FileExistsError):
                generate_sample_db(self.database)
        store.assert_not_called()
        self.assertEqual(self.database.read_bytes(), b"existing unrelated file")

    def test_existing_valid_sample_is_refused_without_changes(self):
        generate_sample_db(self.database)
        before = self.database.read_bytes()
        with self.assertRaises(FileExistsError):
            generate_sample_db(self.database)
        self.assertEqual(self.database.read_bytes(), before)

    def test_relative_destination_is_refused_before_connecting(self):
        with patch("generate_sample_db.InventoryStore") as store:
            with self.assertRaisesRegex(ValueError, "絶対パス"):
                generate_sample_db("relative-sample.sqlite3")
        store.assert_not_called()

    def test_cli_requires_destination_and_reports_errors(self):
        with patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as exc:
                main([])
        self.assertEqual(exc.exception.code, 2)
        with patch("sys.stderr", new_callable=io.StringIO) as output:
            self.assertEqual(main(["relative-sample.sqlite3"]), 1)
        self.assertIn("絶対パス", output.getvalue())

    def test_cli_creates_explicit_destination_and_reports_counts(self):
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(main([str(self.database)]), 0)
        self.assertTrue(self.database.is_file())
        self.assertIn(str(self.database.resolve()), output.getvalue())
        self.assertIn("在庫変動履歴139件", output.getvalue())


if __name__ == "__main__":
    unittest.main()
