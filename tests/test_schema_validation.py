"""Validate actual SQLite definitions using disposable database files only."""

from contextlib import closing
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest

from inventory import InventoryStore
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class SchemaValidationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix=".test-schema-", dir=WORKSPACE)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "valid.sqlite3"
        schema.open_database(self.database).close()
        with closing(sqlite3.connect(self.database)) as connection:
            self.definitions = connection.execute("""
                SELECT type, name, tbl_name, sql FROM sqlite_master
                WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'
                ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END,
                         name
            """).fetchall()

    def copy_schema(self, name, transform):
        path = self.directory / name
        with closing(sqlite3.connect(path)) as connection, connection:
            for kind, object_name, table, sql in self.definitions:
                replacement = transform(kind, object_name, table, sql)
                if replacement is not None:
                    connection.execute(replacement)
            connection.execute(f"PRAGMA user_version = {schema.SCHEMA_VERSION}")
        return path

    def changed_definition(self, object_name, change, filename="invalid.sqlite3"):
        changed = []

        def transform(kind, name, table, sql):
            if name != object_name:
                return sql
            replacement = change(sql)
            self.assertNotEqual(replacement, sql)
            changed.append(name)
            return replacement

        path = self.copy_schema(filename, transform)
        self.assertEqual(changed, [object_name])
        return path

    def assert_schema_rejected_without_changes(self, path):
        original = path.read_bytes()
        files = set(self.directory.iterdir())
        with self.assertRaises(schema.SchemaError):
            schema.open_database(path)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(set(self.directory.iterdir()), files)

    def test_new_database_passes_read_only_classification_and_reopening(self):
        original = self.database.read_bytes()
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            self.assertEqual(schema._classify(reader), "current")
        with closing(schema.open_database(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0],
                             schema.SCHEMA_VERSION)
        self.assertEqual(self.database.read_bytes(), original)

    def test_migrated_database_passes_definition_validation(self):
        path = self.directory / "legacy.sqlite3"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(schema.PRODUCTS_SQL)
            connection.execute("INSERT INTO products VALUES ('OLD', '旧商品', 6, 2, 7)")
        schema.migrate_database(path, self.directory / "temporary-migration-backup.sqlite3")
        with closing(schema.open_database(path)) as connection:
            self.assertEqual(connection.execute("SELECT stock FROM products").fetchone()[0], 7)
            self.assertEqual(connection.execute("SELECT quantity_delta FROM stock_movements").fetchone()[0], 7)

    def test_same_named_update_and_delete_triggers_with_when_zero_are_rejected(self):
        for table in ("product_revisions", "stock_movements"):
            for action in ("update", "delete"):
                name = f"{table}_no_{action}"
                with self.subTest(trigger=name):
                    path = self.changed_definition(
                        name,
                        lambda sql: re.sub(r"\bBEGIN\b", "WHEN 0 BEGIN", sql, count=1,
                                           flags=re.IGNORECASE),
                        filename=f"{name}.sqlite3",
                    )
                    self.assert_schema_rejected_without_changes(path)

    def test_same_named_replace_trigger_with_disabled_condition_is_rejected(self):
        for table in ("product_revisions", "stock_movements"):
            name = f"{table}_no_replace"
            with self.subTest(trigger=name):
                path = self.changed_definition(
                    name,
                    lambda sql: re.sub(r"\bWHEN\b.*?\bBEGIN\b", "WHEN 0 BEGIN", sql,
                                       count=1, flags=re.IGNORECASE | re.DOTALL),
                    filename=f"{name}.sqlite3",
                )
                self.assert_schema_rejected_without_changes(path)

    def test_same_named_trigger_on_wrong_table_is_rejected(self):
        path = self.changed_definition(
            "product_revisions_no_update",
            lambda sql: re.sub(r"\bON\s+product_revisions\b", "ON products", sql,
                               count=1, flags=re.IGNORECASE),
        )
        self.assert_schema_rejected_without_changes(path)

    def test_history_quantity_check_is_required(self):
        path = self.changed_definition(
            "stock_movements",
            lambda sql: re.sub(r"CHECK\s*\(kind\s*!=\s*'shipment'\s+OR\s+quantity_delta\s*<\s*0\)\s*,",
                               "", sql, count=1, flags=re.IGNORECASE),
        )
        self.assert_schema_rejected_without_changes(path)

    def test_history_composite_foreign_key_is_required(self):
        path = self.changed_definition(
            "stock_movements",
            lambda sql: re.sub(
                r"FOREIGN\s+KEY\s*\(product_code\s*,\s*product_revision_id\)\s*"
                r"REFERENCES\s+product_revisions\s*\(product_code\s*,\s*id\)\s*,",
                "", sql, count=1, flags=re.IGNORECASE,
            ),
        )
        self.assert_schema_rejected_without_changes(path)

    def test_history_column_type_and_not_null_are_required(self):
        for name, replacement in (("type", "quantity_delta TEXT NOT NULL"),
                                  ("nullable", "quantity_delta INTEGER")):
            with self.subTest(change=name):
                path = self.changed_definition(
                    "stock_movements",
                    lambda sql: re.sub(r"quantity_delta\s+INTEGER\s+NOT\s+NULL",
                                       replacement, sql, count=1, flags=re.IGNORECASE),
                    filename=f"{name}.sqlite3",
                )
                self.assert_schema_rejected_without_changes(path)

    def test_opening_index_must_exist_and_be_unique(self):
        name = "stock_movements_one_opening_per_product"
        for change in ("missing", "nonunique"):
            with self.subTest(change=change):
                path = self.changed_definition(
                    name,
                    lambda sql: None if change == "missing" else re.sub(
                        r"CREATE\s+UNIQUE\s+INDEX", "CREATE INDEX", sql,
                        count=1, flags=re.IGNORECASE,
                    ),
                    filename=f"index-{change}.sqlite3",
                )
                self.assert_schema_rejected_without_changes(path)

    def test_history_lookup_index_definition_is_checked(self):
        path = self.changed_definition(
            "stock_movements_product_date",
            lambda sql: re.sub(r"business_date\s*,\s*id", "id, business_date", sql,
                               count=1, flags=re.IGNORECASE),
        )
        self.assert_schema_rejected_without_changes(path)

    def test_whitespace_and_sql_case_differences_preserve_valid_schema(self):
        def format_sql(kind, name, table, sql):
            # Change SQL spelling only; quoted literal contents are significant.
            parts = re.split(r"('(?:''|[^'])*')", sql)
            for index in range(0, len(parts), 2):
                parts[index] = re.sub(r"([(),;])", r" \1 ", parts[index].lower())
                parts[index] = re.sub(r"\s+", "\n  ", parts[index])
            return "".join(parts)

        path = self.copy_schema("reformatted.sqlite3", format_sql)
        original = path.read_bytes()
        schema.open_database(path).close()
        self.assertEqual(path.read_bytes(), original)

    def test_string_literal_changes_are_not_treated_as_sql_case_differences(self):
        path = self.changed_definition(
            "stock_movements_one_opening_per_product",
            lambda sql: sql.replace("'opening'", "'OPENING'"),
        )
        self.assert_schema_rejected_without_changes(path)

    def test_uppercase_ascii_identifiers_and_keywords_are_accepted(self):
        def uppercase_sql(kind, name, table, sql):
            parts = re.split(r"('(?:''|[^'])*')", sql)
            parts[::2] = [part.upper() for part in parts[::2]]
            return "".join(parts)

        path = self.copy_schema("uppercase.sqlite3", uppercase_sql)
        original = path.read_bytes()
        schema.open_database(path).close()
        self.assertEqual(path.read_bytes(), original)
        store = InventoryStore(path)
        self.addCleanup(store.close)
        registered = store.add_product("UPPER", "大文字スキーマの商品", 6, 2)
        self.assertEqual(registered.stock, 0)
        received = store.receive("UPPER", 1, 2)
        self.assertEqual(received.stock, 8)
        self.assertEqual(store.get_product("UPPER"), received)
        self.assertEqual(store.list_products(), [received])

    def test_quoted_identifiers_are_accepted(self):
        identifiers = {name for _, name, _, _ in self.definitions}
        with closing(sqlite3.connect(self.database)) as connection:
            for table in ("products", "product_revisions", "stock_movements"):
                identifiers.update(row[1] for row in connection.execute(f"PRAGMA table_info({table})"))

        def quote_identifiers(kind, name, table, sql):
            parts = re.split(r"('(?:''|[^'])*')", sql)
            for index in range(0, len(parts), 2):
                parts[index] = re.sub(
                    r"[A-Za-z_][A-Za-z_0-9]*",
                    lambda match: f'"{match[0]}"' if match[0].lower() in identifiers else match[0],
                    parts[index],
                )
            return "".join(parts)

        path = self.copy_schema("quoted.sqlite3", quote_identifiers)
        original = path.read_bytes()
        schema.open_database(path).close()
        self.assertEqual(path.read_bytes(), original)

    def test_unicode_long_s_identifier_is_not_ascii_case_equivalent(self):
        path = self.changed_definition(
            "product_revisions",
            lambda sql: re.sub(r"\bcase_size\b", "caſe_size", sql),
        )
        self.assert_schema_rejected_without_changes(path)

    def test_validated_schema_preserves_stock_history_and_rejects_mutation(self):
        store = InventoryStore(self.database)
        self.addCleanup(store.close)
        store.add_product("SAFE", "検証用商品", 6, 2)
        store.receive("SAFE", 2, 1)
        store.ship("SAFE", 3)
        connection = store._connection
        total = connection.execute("SELECT SUM(quantity_delta) FROM stock_movements").fetchone()[0]
        self.assertEqual((store.get_product("SAFE").stock, total), (10, 10))
        for table in ("product_revisions", "stock_movements"):
            before = connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
            values = list(before[0])
            values[columns.index("recorded_at")] = "2000-01-01T00:00:00Z"
            for statement, arguments in (
                (f"UPDATE {table} SET recorded_at = recorded_at", ()),
                (f"DELETE FROM {table}", ()),
                (f"INSERT OR REPLACE INTO {table} VALUES ({','.join('?' for _ in values)})", values),
            ):
                with self.subTest(table=table, statement=statement):
                    with self.assertRaises(sqlite3.IntegrityError):
                        with connection:
                            connection.execute(statement, arguments)
                    self.assertEqual(connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall(), before)
        self.assertEqual(store.get_product("SAFE").stock, 10)


if __name__ == "__main__":
    unittest.main()
