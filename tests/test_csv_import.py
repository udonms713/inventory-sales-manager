"""CSV parsing and atomic writes against new temporary SQLite databases."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import schema
from inventory import InventoryStore, MAX_INTEGER, ValidationError


WORKSPACE = Path(__file__).resolve().parents[1]
HEADER = '商品コード,商品名,ケース入数,発注点,初期在庫数\r\n'


class CsvImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='.test-csv-', dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / 'new.sqlite3'
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)

    def read(self, body='0001,ノート,12,6,24\r\n0002,鉛筆,6,3,0\r\n', *, bom=False):
        from csv_import import read_product_csv
        path = self.directory / 'input.csv'
        path.write_bytes((HEADER + body).encode('utf-8-sig' if bom else 'utf-8'))
        return read_product_csv(path)

    def snapshot(self):
        return tuple(tuple(tuple(row) for row in self.store._connection.execute(
            f'SELECT * FROM {table} ORDER BY 1'))
            for table in ('products', 'product_revisions', 'stock_movements', 'sqlite_sequence'))

    def test_empty_database_and_exact_history_contents(self):
        rows = self.read()
        result = self.store.import_products(rows)
        self.assertEqual((result.product_count, result.total_stock), (2, 24))
        self.assertEqual([p.code for p in self.store.list_products()], ['0001', '0002'])
        for row in rows:
            self.assertEqual(self.store.get_product(row.code).stock, row.stock)
            revisions = self.store.list_product_history(row.code).items
            movements = self.store.list_stock_history(product_code=row.code).items
            self.assertEqual(len(revisions), 1)
            self.assertEqual(revisions[0].operation, 'create')
            self.assertEqual(revisions[0].after.name, row.name)
            self.assertEqual(len(movements), 1)
            self.assertEqual((movements[0].kind, movements[0].quantity_delta,
                              movements[0].product_revision_id), ('opening', row.stock, revisions[0].id))
        self.assertEqual(self.store._connection.execute('PRAGMA user_version').fetchone()[0], 1)
        self.assertEqual(self.store._connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_existing_database_is_unchanged_and_schema_is_unchanged(self):
        self.store.add_product('OLD', '既存商品', 6, 1)
        self.store.receive('OLD', 2, 1)
        before = self.snapshot()
        ddl = self.store._connection.execute('SELECT * FROM sqlite_master').fetchall()
        self.store.import_products(self.read())
        for index, table in enumerate(('products', 'product_revisions', 'stock_movements')):
            code_column = 'code' if table == 'products' else 'product_code'
            old = tuple(tuple(r) for r in self.store._connection.execute(
                f'SELECT * FROM {table} WHERE {code_column} = ? ORDER BY 1', ('OLD',)))
            self.assertEqual(old, before[index])
        self.assertEqual(self.store._connection.execute('SELECT * FROM sqlite_master').fetchall(), ddl)

    def test_bom_and_quoted_commas_quotes_and_newlines(self):
        for bom in (False, True):
            with self.subTest(bom=bom):
                rows = self.read('0001," ノート,\r\n""限定"" ",0012,06,00024\r\n', bom=bom)
                self.assertEqual((rows[0].code, rows[0].name, rows[0].stock),
                                 ('0001', 'ノート,\r\n"限定"', 24))

    def test_physical_line_numbers_after_multiline_field_and_line_endings(self):
        with self.assertRaisesRegex(ValidationError, '4行目.*初期在庫数'):
            self.read('A,"複数\n行",1,0,0\nB,商品,1,0,-1\n')
        for newline in ('\n', '\r\n', '\r'):
            with self.subTest(newline=newline):
                self.assertEqual(len(self.read(('A,商品,1,0,0' + newline + 'B,商品,1,0,0' + newline))), 2)

    def test_preview_is_readonly_and_entire_import_has_one_commit(self):
        statements = []
        self.store._connection.set_trace_callback(statements.append)
        rows = self.store.prepare_product_import(self.read())
        self.assertTrue(all(statement.startswith('SELECT') for statement in statements))
        statements.clear()
        self.store.import_products(rows)
        self.assertEqual([s for s in statements if s.startswith(('BEGIN', 'COMMIT', 'ROLLBACK'))],
                         ['BEGIN IMMEDIATE', 'COMMIT'])

    def test_invalid_rows_have_physical_line_and_column_and_never_write(self):
        cases = [
            ('X,商品,0,0,0\n', 'ケース入数'), ('X,商品,1,-1,0\n', '発注点'),
            ('X,商品,1,0,\n', '初期在庫数'), ('X,商品,1,0,1.5\n', '初期在庫数'),
            ('X,商品,1,0,１\n', '初期在庫数'), ('X,商品,1,0,+1\n', '初期在庫数'),
            (f'X,商品,1,0,{MAX_INTEGER + 1}\n', '初期在庫数'),
            ('X,商品,1,0,1e2\n', '初期在庫数'), (' ,商品,1,0,0\n', '商品コード'),
            ('X, ,1,0,0\n', '商品名'), ('X,商品,1,0\n', '列数'),
            ('X,商品,1,0,0,extra\n', '列数'), ('\n', '列数'),
            ('X,不正"引用,1,0,0\n', '商品名'), ('X,"不正"x,1,0,0\n', '商品名'),
            ('X,"閉じない,1,0,0\n', '商品名'),
        ]
        before = self.snapshot()
        for invalid, column in cases:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValidationError) as caught:
                    self.read('GOOD,正常,1,0,1\n' + invalid)
                self.assertIn('3行目', str(caught.exception))
                self.assertIn(column, str(caught.exception))
                self.assertEqual(self.snapshot(), before)

    def test_header_empty_file_no_data_and_encoding_errors(self):
        from csv_import import read_product_csv
        path = self.directory / 'bad.csv'
        for data in (b'', HEADER.encode(), ('商品名,商品コード,ケース入数,発注点,初期在庫数\n').encode(),
                     (HEADER + 'X,ノート,1,0,0\n').encode('cp932'),
                     HEADER.encode() + b'X,\xff,1,0,0\n'):
            with self.subTest(data=data):
                path.write_bytes(data)
                with self.assertRaises(ValidationError) as caught:
                    read_product_csv(path)
                self.assertIn('行目', str(caught.exception))

    def test_duplicates_reject_and_case_remains_distinct(self):
        with self.assertRaisesRegex(ValidationError, '3行目.*商品コード'):
            self.read('X,商品,1,0,1\nX,商品,1,0,2\n')
        self.store.import_products(self.read('X,商品,1,0,0\nx,商品,1,0,0\n'))
        self.assertEqual(len(self.store.list_products()), 2)

    def test_repeat_and_existing_duplicate_reject_entire_batch(self):
        rows = self.read()
        self.store.import_products(rows)
        before = self.snapshot()
        with self.assertRaisesRegex(ValidationError, '2行目.*商品コード'):
            self.store.import_products(rows)
        with self.assertRaisesRegex(ValidationError, '3行目.*商品コード'):
            self.store.import_products(self.read('NEW,商品,1,0,1\n0001,商品,1,0,1\n'))
        self.assertEqual(self.snapshot(), before)

    def test_preview_rechecks_duplicates_after_confirmation(self):
        rows = self.store.prepare_product_import(self.read())
        other = InventoryStore(self.database)
        try:
            other.add_product('0002', '別接続', 1, 0)
        finally:
            other.close()
        before = self.snapshot()
        with self.assertRaisesRegex(ValidationError, '3行目.*商品コード'):
            self.store.import_products(rows)
        self.assertEqual(self.snapshot(), before)

    def test_late_invalid_api_row_is_atomic(self):
        from dataclasses import replace
        rows = self.read()
        rows = (rows[0], replace(rows[1], stock=-1))
        before = self.snapshot()
        with self.assertRaises(ValidationError):
            self.store.import_products(rows)
        self.assertEqual(self.snapshot(), before)

    def test_revision_and_opening_failure_roll_back_all_rows(self):
        rows = self.read()
        for table in ('product_revisions', 'stock_movements'):
            with self.subTest(table=table):
                self.store._connection.execute(f'''CREATE TRIGGER fail_import BEFORE INSERT ON {table}
                    WHEN NEW.product_code = '0002' BEGIN SELECT RAISE(ABORT, 'injected'); END''')
                before = self.snapshot()
                with self.assertRaises(sqlite3.Error):
                    self.store.import_products(rows)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(self.store._connection.in_transaction)
                self.store._connection.execute('DROP TRIGGER fail_import')

    def test_actual_database_mismatch_is_rolled_back(self):
        self.store._connection.execute('''CREATE TRIGGER corrupt_import AFTER INSERT ON products
            WHEN NEW.code = '0002' BEGIN UPDATE products SET stock = stock + 1 WHERE code = NEW.code; END''')
        before = self.snapshot()
        with self.assertRaisesRegex(ValidationError, '整合性'):
            self.store.import_products(self.read())
        self.assertEqual(self.snapshot(), before)

    def test_count_mismatch_is_rolled_back(self):
        self.store._connection.execute('''CREATE TRIGGER extra_import AFTER INSERT ON products
            WHEN NEW.code = '0002' BEGIN INSERT INTO products VALUES ('EXTRA', '余分', 1, 0, 0); END''')
        before = self.snapshot()
        with self.assertRaisesRegex(ValidationError, '整合性'):
            self.store.import_products(self.read())
        self.assertEqual(self.snapshot(), before)

    def test_japan_import_start_date_and_single_instant_across_boundary(self):
        rows = self.store.prepare_product_import(self.read())
        before = datetime(2026, 11, 2, 14, 59, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 2, 15, 0, 1, tzinfo=timezone.utc)
        with patch('schema.datetime') as clock:
            clock.now.side_effect = [before, after, after, after]
            self.store.import_products(rows)
            self.assertEqual(clock.now.call_count, 1)
        for table in ('product_revisions', 'stock_movements'):
            self.assertEqual({r[0] for r in self.store._connection.execute(f'SELECT business_date FROM {table}')},
                             {'2026-11-02'})
            self.assertEqual({r[0] for r in self.store._connection.execute(f'SELECT recorded_at FROM {table}')},
                             {'2026-11-02T14:59:59.000000Z'})

    def test_sqlite_integer_boundary_and_python_total(self):
        rows = self.read(f'A,商品,{MAX_INTEGER},{MAX_INTEGER},{MAX_INTEGER}\nB,商品,1,0,{MAX_INTEGER}\n')
        self.assertEqual(self.store.import_products(rows).total_stock, MAX_INTEGER * 2)

    def test_lock_failure_writes_nothing(self):
        rows = self.read()
        other = sqlite3.connect(self.database)
        self.addCleanup(other.close)
        other.execute('BEGIN IMMEDIATE')
        self.store._connection.execute('PRAGMA busy_timeout = 20')
        with self.assertRaisesRegex(schema.DatabaseBusyError, 'DBが使用中'):
            self.store.import_products(rows)
        other.rollback()
        self.assertEqual(self.store.list_products(), [])

    def test_concurrent_import_commits_exactly_once(self):
        rows = self.read()
        barrier = Barrier(2)
        def attempt():
            store = InventoryStore(self.database)
            try:
                barrier.wait(timeout=10)
                try:
                    store.import_products(rows)
                    return 'success'
                except ValidationError:
                    return 'duplicate'
            finally:
                store.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt) for _ in range(2)]
            self.assertCountEqual([f.result(timeout=20) for f in futures], ['success', 'duplicate'])
        self.assertEqual([len(r) for r in self.snapshot()[:3]], [2, 2, 2])


if __name__ == '__main__':
    unittest.main()
