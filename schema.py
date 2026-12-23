"""SQLite schema initialization and explicit, backed-up legacy migration.

Importing this module never opens a database. Normal startup only initializes
empty databases; a legacy database requires an explicit migrate_database call.
"""

from datetime import datetime, timedelta, timezone
from contextlib import closing
from pathlib import Path
import os
import re
import sqlite3
from time import monotonic

import procurement_schema
import demo_paths


SCHEMA_VERSION = 1
V2_SCHEMA_VERSION = 2
V3_SCHEMA_VERSION = 3
V4_SCHEMA_VERSION = 4
BUSY_TIMEOUT_MS = 5000
DB_BUSY_MESSAGE = "DBが使用中です。しばらくしてからもう一度お試しください"
_SQL_CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
JST = timezone(timedelta(hours=9))
PRODUCT_COLUMNS = ("code", "name", "case_size", "reorder_point", "stock")
_V1_TABLES = {"products", "product_revisions", "stock_movements"}
PRODUCTS_SQL = """
    CREATE TABLE products (
        code TEXT PRIMARY KEY NOT NULL CHECK(length(trim(code)) > 0),
        name TEXT NOT NULL CHECK(length(trim(name)) > 0),
        case_size INTEGER NOT NULL
            CHECK(typeof(case_size) = 'integer' AND case_size >= 1),
        reorder_point INTEGER NOT NULL
            CHECK(typeof(reorder_point) = 'integer' AND reorder_point >= 0),
        stock INTEGER NOT NULL DEFAULT 0
            CHECK(typeof(stock) = 'integer' AND stock >= 0)
    )
"""


class SchemaError(sqlite3.DatabaseError):
    """An unsupported or inconsistent schema was found."""


class MigrationRequiredError(SchemaError):
    """Legacy databases must never be migrated by normal startup."""


class UnsupportedSchemaError(SchemaError):
    """The database version is not supported by this application."""


class DatabaseBusyError(SchemaError):
    """SQLite could not acquire a lock within the configured wait."""


class DatabaseCorruptError(SchemaError):
    """SQLite reported corruption or a non-SQLite file."""


class DatabaseRecoveryError(SchemaError):
    """Read-only inspection cannot perform the recovery SQLite requires."""


def _database_error(exc: sqlite3.Error) -> sqlite3.Error:
    if isinstance(exc, SchemaError):
        return exc
    code = getattr(exc, "sqlite_errorcode", 0) & 255
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return DatabaseBusyError(DB_BUSY_MESSAGE)
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return DatabaseCorruptError("DBが破損しているか、SQLite形式ではありません。")
    if code == sqlite3.SQLITE_READONLY:
        return DatabaseRecoveryError(
            "DBの読み取り専用確認に失敗しました。ジャーナル回復が必要な場合は、"
            "書込みを停止してDBの状態を確認してください。旧DBの自動回復・移行は行いません。")
    return exc


def database_error_message(exc: Exception) -> str:
    """Use the same SQLite error categories at startup and in the GUI."""
    return str(_database_error(exc) if isinstance(exc, sqlite3.Error) else exc)


def current_timestamps() -> tuple[str, str]:
    """Return the processing date in Japan and the same instant in UTC."""
    now = datetime.now(timezone.utc)
    return (now.astimezone(JST).date().isoformat(),
            now.isoformat(timespec="microseconds").replace("+00:00", "Z"))


def _connect(path: Path, mode: str) -> sqlite3.Connection:
    demo_paths.check_db(path, mode)
    connection = sqlite3.connect(path.resolve().as_uri() + f"?mode={mode}",
                                 uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys = ON")
    except Exception:
        connection.close()
        raise
    return connection


def _require_offline_rollback_file(path: Path, *, check_journal: bool = True) -> None:
    """Avoid even read-only SQLite side effects on WAL or recovery state.

    Explicit migration requires quiescent rollback-journal files.
    It never changes journal mode, checkpoints a WAL, or removes sidecars.
    """
    path = path.resolve()
    suffixes = ("-wal", "-shm", "-journal") if check_journal else ("-wal", "-shm")
    sidecars = [Path(str(path) + suffix) for suffix in suffixes]
    needs_recovery = any(sidecar.exists() for sidecar in sidecars)
    wal_header = False
    if path.exists():
        with path.open("rb") as database_file:
            header = database_file.read(20)
        wal_header = (len(header) >= 20 and header.startswith(b"SQLite format 3\x00")
                      and (header[18] == 2 or header[19] == 2))
    if wal_header or needs_recovery:
        raise MigrationRequiredError(
            "DBの移行が必要です、またはDBの状態を整備する必要があります。"
            "WAL形式・処理中・復旧待ちのDBには接続しません。")


def _objects(connection: sqlite3.Connection) -> list[tuple]:
    return [tuple(row) for row in connection.execute("""
        SELECT type, name, tbl_name, sql FROM main.sqlite_master
        WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name
    """)]


def _version(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA main.user_version").fetchone()[0]


def _validate_products(connection: sqlite3.Connection) -> None:
    columns = connection.execute("PRAGMA main.table_info(products)").fetchall()
    expected = (("code", "TEXT", 1, 1), ("name", "TEXT", 1, 0),
                ("case_size", "INTEGER", 1, 0),
                ("reorder_point", "INTEGER", 1, 0), ("stock", "INTEGER", 1, 0))
    actual = tuple((name.translate(_SQL_CASE), column_type.upper(), notnull, primary_key)
                   for _, name, column_type, notnull, _, primary_key in columns)
    if actual != expected:
        raise SchemaError("productsテーブルの構造を認識できません。")


def _sql_tokens(sql: str) -> tuple[str, ...]:
    """Ignore formatting and identifier case, but preserve string literals.

    This compares this version's own DDL, not arbitrary equivalent SQL schemas.
    Quoted identifiers, comments and SQLite's trailing-semicolon normalization
    do not change the definition; string literal contents do.
    """
    tokens = re.findall(
        r"--[^\n]*|/\*[\s\S]*?\*/|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|"
        r"`(?:``|[^`])*`|\[[^\]]*\]|[\w$]+|!=|<>|<=|>=|==|[^\s]", sql)
    normalized = []
    for token in tokens:
        if token.startswith(("--", "/*")):
            continue
        if token.startswith("'"):
            normalized.append(token)
        elif token.startswith(('"', '`', '[')):
            normalized.append(token[1:-1].replace(token[0] * 2, token[0]).translate(_SQL_CASE))
        else:
            normalized.append(token.translate(_SQL_CASE))
    if normalized and normalized[-1] == ";":
        normalized.pop()
    return tuple(normalized)


def _classify(connection: sqlite3.Connection) -> str:
    version = _version(connection)
    if version == V4_SCHEMA_VERSION:
        _validate_v4_schema(connection)
        return "current"
    if version == V3_SCHEMA_VERSION:
        _validate_v3_schema(connection)
        return "current"
    if version == V2_SCHEMA_VERSION:
        _validate_v2_schema(connection)
        return "current"
    if version not in (0, SCHEMA_VERSION):
        raise UnsupportedSchemaError(f"未対応のDBバージョンです: {version}")
    objects = _objects(connection)
    if version == 0 and not objects:
        return "empty"
    tables = {row[1].translate(_SQL_CASE) for row in objects if row[0] == "table"}
    _validate_products(connection)
    if version == 0:
        if tables != {"products"}:
            raise SchemaError("旧DBに認識できないテーブルがあります。移行を中止します。")
        return "legacy"
    if tables != _V1_TABLES:
        raise SchemaError("履歴テーブルの構造が不完全です。")
    definitions = {"products": PRODUCTS_SQL, **dict(_history_definitions())}
    actual_sql = {row[1].translate(_SQL_CASE): row[3] for row in objects}
    for name, expected in definitions.items():
        actual = actual_sql.get(name)
        if actual is None or _sql_tokens(actual) != _sql_tokens(expected):
            raise SchemaError(f"DBのスキーマが不正です: {name}の定義が一致しません。")
    return "current"


def _history_definitions():
    """The single source of DDL for creation, migration and read-only validation."""
    yield "product_revisions", """
        CREATE TABLE product_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_code TEXT NOT NULL REFERENCES products(code),
            operation TEXT NOT NULL CHECK(operation IN ('migration', 'create', 'update')),
            business_date TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            name TEXT NOT NULL CHECK(length(trim(name)) > 0),
            case_size INTEGER NOT NULL
                CHECK(typeof(case_size) = 'integer' AND case_size >= 1),
            reorder_point INTEGER NOT NULL
                CHECK(typeof(reorder_point) = 'integer' AND reorder_point >= 0),
            UNIQUE(product_code, id)
        )
    """
    yield "stock_movements", """
        CREATE TABLE stock_movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_code TEXT NOT NULL REFERENCES products(code),
            product_revision_id INTEGER NOT NULL,
            kind TEXT NOT NULL
                CHECK(kind IN ('opening', 'receipt', 'shipment', 'adjustment', 'reversal')),
            quantity_delta INTEGER NOT NULL CHECK(typeof(quantity_delta) = 'integer'),
            business_date TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            receive_cases INTEGER,
            receive_bottles INTEGER,
            case_size_at_receipt INTEGER,
            reversal_of_id INTEGER UNIQUE REFERENCES stock_movements(id),
            reason TEXT,
            supplier TEXT,
            purchase_total_yen INTEGER CHECK(purchase_total_yen IS NULL OR
                (typeof(purchase_total_yen) = 'integer' AND purchase_total_yen >= 0)),
            sale_unit_price_yen INTEGER CHECK(sale_unit_price_yen IS NULL OR
                (typeof(sale_unit_price_yen) = 'integer' AND sale_unit_price_yen >= 0)),
            UNIQUE(product_code, id),
            FOREIGN KEY(product_code, product_revision_id)
                REFERENCES product_revisions(product_code, id),
            FOREIGN KEY(product_code, reversal_of_id)
                REFERENCES stock_movements(product_code, id),
            CHECK(kind = 'opening' OR quantity_delta != 0),
            CHECK(kind != 'opening' OR quantity_delta >= 0),
            CHECK(kind != 'receipt' OR quantity_delta > 0),
            CHECK(kind != 'shipment' OR quantity_delta < 0),
            CHECK((kind = 'reversal' AND reversal_of_id IS NOT NULL) OR
                  (kind != 'reversal' AND reversal_of_id IS NULL)),
            CHECK((kind = 'receipt' AND
                typeof(receive_cases) = 'integer' AND receive_cases >= 0 AND
                typeof(receive_bottles) = 'integer' AND receive_bottles >= 0 AND
                typeof(case_size_at_receipt) = 'integer' AND case_size_at_receipt >= 1 AND
                typeof(receive_cases * case_size_at_receipt + receive_bottles) = 'integer' AND
                quantity_delta = receive_cases * case_size_at_receipt + receive_bottles)
                OR (kind != 'receipt' AND receive_cases IS NULL AND
                    receive_bottles IS NULL AND case_size_at_receipt IS NULL))
        )
    """
    yield "stock_movements_one_opening_per_product", """
        CREATE UNIQUE INDEX stock_movements_one_opening_per_product
        ON stock_movements(product_code) WHERE kind = 'opening'
    """
    yield "stock_movements_product_date", """
        CREATE INDEX stock_movements_product_date
        ON stock_movements(product_code, business_date, id)
    """
    for table in ("product_revisions", "stock_movements"):
        for action in ("update", "delete"):
            yield f"{table}_no_{action}", f"""
                CREATE TRIGGER {table}_no_{action} BEFORE {action.upper()} ON {table}
                BEGIN SELECT RAISE(ABORT, 'history is append-only'); END
            """
        conflicts = f"EXISTS(SELECT 1 FROM {table} WHERE id = NEW.id)"
        if table == "stock_movements":
            conflicts += """ OR (NEW.kind = 'opening' AND EXISTS(
                SELECT 1 FROM stock_movements
                WHERE kind = 'opening' AND product_code = NEW.product_code))
                OR (NEW.reversal_of_id IS NOT NULL AND EXISTS(
                SELECT 1 FROM stock_movements WHERE reversal_of_id = NEW.reversal_of_id))"""
        # REPLACE can bypass DELETE triggers when recursive_triggers is OFF,
        # including on external connections. Reject conflicts before deletion.
        yield f"{table}_no_replace", f"""
            CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table}
            WHEN {conflicts}
            BEGIN SELECT RAISE(ABORT, 'history is append-only'); END
        """


def _create_history_tables(connection: sqlite3.Connection) -> None:
    """Execute statements individually so callers control the DDL transaction."""
    for _, statement in _history_definitions():
        connection.execute(statement)


def _initialize_empty(connection: sqlite3.Connection) -> None:
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        state = _classify(connection)
        if state == "current":
            return
        if state != "empty":
            raise MigrationRequiredError("DBの移行が必要です。専用の移行処理を実行してください。")
        connection.execute(PRODUCTS_SQL)
        _create_history_tables(connection)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _open_database(db_path: str | Path) -> sqlite3.Connection:
    """Open a current database, or initialize a genuinely empty database.

    Existing databases are inspected using a read-only connection first. Legacy
    databases are rejected before opening a read-write connection.
    """
    path = Path(db_path).resolve()
    if path.exists():
        # Let SQLite handle ordinary locks, WAL and non-hot journals. A hot
        # rollback journal that requires writes fails on this read-only handle;
        # never retry inspection with a writable handle for an unknown schema.
        inspection = _connect(path, "ro")
        try:
            state = _classify(inspection)
            if state == "legacy":
                raise MigrationRequiredError("DBの移行が必要です。専用の移行処理を実行してください。")
        finally:
            inspection.close()
    else:
        try:
            # Exclusive creation also handles another opener racing this call.
            with path.open("xb"):
                pass
        except FileExistsError:
            return open_database(path)
    connection = _connect(path, "rw")
    try:
        state = _classify(connection)
        if state == "legacy":
            raise MigrationRequiredError("DBの移行が必要です。専用の移行処理を実行してください。")
        if state == "empty":
            _initialize_empty(connection)
        return connection
    except Exception:
        connection.close()
        raise


def open_database(db_path: str | Path) -> sqlite3.Connection:
    try:
        return _open_database(db_path)
    except sqlite3.Error as exc:
        error = _database_error(exc)
        if error is exc:
            raise
        raise error from exc


def _product_snapshot(connection: sqlite3.Connection) -> list[tuple]:
    return [tuple(row) for row in connection.execute(
        "SELECT code, name, case_size, reorder_point, stock FROM products ORDER BY code")]


def _integrity_check(connection: sqlite3.Connection) -> None:
    results = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    if results != ["ok"]:
        raise SchemaError("SQLite整合性検査に失敗しました: " + "; ".join(results))


def _require_legacy(connection: sqlite3.Connection) -> None:
    state = _classify(connection)
    if state == "current":
        raise SchemaError("このDBは移行済みです。二重移行はできません。")
    if state != "legacy":
        raise SchemaError("移行対象はproductsテーブルを持つ旧DBだけです。")


def _migrate_database(db_path: str | Path, backup_path: str | Path) -> None:
    """Explicitly migrate a legacy file after making a verified, unique backup.

    All source changes, including DDL and user_version, share one transaction.
    A backup is never overwritten. Call only after arranging that legacy clients
    will not resume writes; concurrent changes detected after backup abort the
    migration rather than accepting an out-of-date backup.
    """
    source_path, destination_path = Path(db_path).resolve(), Path(backup_path).resolve()
    if source_path.resolve() == destination_path.resolve() or (
            destination_path.exists() and os.path.samefile(source_path, destination_path)):
        raise SchemaError("移行元DBとバックアップ先は別ファイルにしてください。")

    _require_offline_rollback_file(source_path, check_journal=False)
    source = _connect(source_path, "ro")
    backup = None
    try:
        _require_legacy(source)
        # Wait for normal writers before rejecting a leftover migration sidecar.
        # BEGIN alone does not change data/schema. Do not create a backup on a
        # lock timeout. Release this probe before the read-only Backup API pass;
        # the final lock and snapshot comparison still detect subsequent writes.
        probe = _connect(source_path, "rw")
        try:
            probe.execute("BEGIN IMMEDIATE")
            _require_offline_rollback_file(source_path)
        finally:
            probe.rollback()
            probe.close()
        with destination_path.open("xb"):
            pass
        backup = _connect(destination_path, "rw")
        deadline = monotonic() + BUSY_TIMEOUT_MS / 1000

        def check_backup_lock(status, _remaining, _total):
            # sqlite3.backup retries SQLITE_BUSY independently of busy_timeout.
            if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and monotonic() >= deadline:
                raise DatabaseBusyError(DB_BUSY_MESSAGE)

        source.backup(backup, progress=check_backup_lock, sleep=0.01)
        _integrity_check(backup)
        _require_legacy(backup)
        before = _product_snapshot(backup)
        before_schema = _objects(backup)
    finally:
        if backup is not None:
            backup.close()
        source.close()

    _require_offline_rollback_file(source_path, check_journal=False)
    connection = _connect(source_path, "rw")
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            _require_offline_rollback_file(source_path)
            _require_legacy(connection)
            if _objects(connection) != before_schema or _product_snapshot(connection) != before:
                raise SchemaError("バックアップ後に旧DBが変更されました。移行を中止します。")
            _create_history_tables(connection)
            business_date, recorded_at = current_timestamps()
            for code, name, case_size, reorder_point, stock in before:
                cursor = connection.execute("""
                    INSERT INTO product_revisions
                        (product_code, operation, business_date, recorded_at,
                         name, case_size, reorder_point)
                    VALUES (?, 'migration', ?, ?, ?, ?, ?)
                """, (code, business_date, recorded_at, name, case_size, reorder_point))
                connection.execute("""
                    INSERT INTO stock_movements
                        (product_code, product_revision_id, kind, quantity_delta,
                         business_date, recorded_at, reason)
                    VALUES (?, ?, 'opening', ?, ?, ?, '履歴導入時の期首在庫')
                """, (code, cursor.lastrowid, stock, business_date, recorded_at))
            if _product_snapshot(connection) != before:
                raise SchemaError("移行前後の商品情報・在庫数が一致しません。")
            # Python integers avoid overflow in SQLite SUM for long-lived ledgers.
            balances = {row[0]: 0 for row in before}
            for row in connection.execute("SELECT product_code, quantity_delta FROM stock_movements"):
                balances[row[0]] += row[1]
            if any(balances[row[0]] != row[4] for row in before):
                raise SchemaError("履歴合計と現在庫が一致しません。")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise SchemaError("履歴の外部キー整合性検査に失敗しました。")
            _integrity_check(connection)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    finally:
        connection.close()


def migrate_database(db_path: str | Path, backup_path: str | Path) -> None:
    """Explicit, backed-up migration; normal startup never calls this function."""
    try:
        _migrate_database(db_path, backup_path)
    except sqlite3.Error as exc:
        error = _database_error(exc)
        if error is exc:
            raise
        raise error from exc


def schema_definitions(version: int):
    """Yield the canonical definitions for an explicitly selected version."""
    if version == V4_SCHEMA_VERSION:
        import v4_schema
        yield from v4_schema.definitions(schema_definitions(V3_SCHEMA_VERSION))
        return
    if version == V3_SCHEMA_VERSION:
        for name, statement in schema_definitions(V2_SCHEMA_VERSION):
            if name == "products":
                head, tail = statement.rsplit(")", 1)
                statement = head.rstrip() + ",\n" + SALE_PRICE_COLUMN + ")" + tail
            elif name == "product_revisions":
                statement = statement.replace("UNIQUE(product_code, id)",
                                              SALE_PRICE_COLUMN + ", UNIQUE(product_code, id)")
            yield name, statement
        yield from _sales_definitions()
        return
    if version not in (SCHEMA_VERSION, V2_SCHEMA_VERSION):
        raise UnsupportedSchemaError(f"未対応のDBバージョンです: {version}")
    yield "products", PRODUCTS_SQL
    yield from _history_definitions()
    if version == V2_SCHEMA_VERSION:
        yield from procurement_schema.definitions()


def _validate_v2_schema(connection: sqlite3.Connection) -> None:
    base = dict(schema_definitions(SCHEMA_VERSION))
    procurement = dict(procurement_schema.definitions())
    required = base.keys() | procurement.keys()
    actual = {}
    error = "v2スキーマが正規の定義と一致しません。"
    for kind, name, table, sql in _objects(connection):
        key = name.translate(_SQL_CASE)
        # Legacy views and indexes on v1 tables may survive migration.
        # A required name must still identify exactly one required definition.
        if key not in required and (
                kind == "view" or (kind == "index" and table.translate(_SQL_CASE) in _V1_TABLES)):
            continue
        if key in actual or sql is None:
            raise SchemaError(error)
        actual[key] = sql.strip()
    if (actual.keys() != required
            or any(_sql_tokens(actual[name]) != _sql_tokens(sql) for name, sql in base.items())
            or any(actual[name] != sql.strip() for name, sql in procurement.items())):
        raise SchemaError(error)


SALE_PRICE_COLUMN = """sale_unit_price_yen INTEGER CHECK(sale_unit_price_yen IS NULL OR
    (typeof(sale_unit_price_yen) = 'integer' AND sale_unit_price_yen >= 0))"""


def _sales_definitions():
    """Append-only shipment metadata, followed by sale price revisions."""
    yield "shipment_revisions", f"""
        CREATE TABLE shipment_revisions (
            shipment_movement_id INTEGER NOT NULL REFERENCES stock_movements(id),
            revision_no INTEGER NOT NULL CHECK(typeof(revision_no) = 'integer' AND revision_no >= 0),
            shipment_kind TEXT NOT NULL CHECK(shipment_kind IN ('SALE', 'VENDING_RESTOCK', 'OTHER')),
            {SALE_PRICE_COLUMN},
            other_reason TEXT CHECK(other_reason IS NULL OR
                ({procurement_schema._text_check('other_reason', 200)})),
            recorded_at TEXT NOT NULL CHECK(typeof(recorded_at) = 'text' AND length(recorded_at) > 0),
            PRIMARY KEY(shipment_movement_id, revision_no),
            CHECK(shipment_kind = 'SALE' OR sale_unit_price_yen IS NULL),
            CHECK(shipment_kind = 'OTHER' OR other_reason IS NULL)
        ) WITHOUT ROWID
    """
    for action in ("update", "delete"):
        yield f"shipment_revisions_no_{action}", f"""
            CREATE TRIGGER shipment_revisions_no_{action} BEFORE {action.upper()} ON shipment_revisions
            BEGIN SELECT RAISE(ABORT, '出荷付帯情報は追記専用です。'); END
        """
    yield "shipment_revisions_guard_insert", """
        CREATE TRIGGER shipment_revisions_guard_insert BEFORE INSERT ON shipment_revisions
        BEGIN
            SELECT RAISE(ABORT, '出荷履歴が見つかりません。') WHERE NOT EXISTS(
                SELECT 1 FROM stock_movements WHERE id = NEW.shipment_movement_id AND kind = 'shipment');
            SELECT RAISE(ABORT, '取消済みの販売は確定できません。') WHERE EXISTS(
                SELECT 1 FROM stock_movements WHERE reversal_of_id = NEW.shipment_movement_id);
            SELECT RAISE(ABORT, '出荷付帯情報の版番号が競合しています。') WHERE NEW.revision_no IS NOT (
                SELECT COALESCE(MAX(revision_no), -1) + 1 FROM shipment_revisions
                WHERE shipment_movement_id = NEW.shipment_movement_id);
            SELECT RAISE(ABORT, '販売単価の確定・変更だけを追記できます。') WHERE NEW.revision_no > 0 AND (
                NEW.shipment_kind != 'SALE' OR NEW.sale_unit_price_yen IS NULL OR NOT EXISTS(
                    SELECT 1 FROM shipment_revisions p WHERE p.shipment_movement_id = NEW.shipment_movement_id
                    AND p.revision_no = NEW.revision_no - 1 AND p.shipment_kind = 'SALE'
                    AND p.sale_unit_price_yen IS NOT NEW.sale_unit_price_yen
                    AND p.other_reason IS NEW.other_reason));
        END
    """


def _validate_v3_schema(connection):
    expected = dict(schema_definitions(V3_SCHEMA_VERSION))
    actual = {}
    for kind, name, table, sql in _objects(connection):
        key = name.translate(_SQL_CASE)
        if key not in expected and (kind == "view" or (
                kind == "index" and table.translate(_SQL_CASE) in _V1_TABLES)):
            continue
        if key in actual or sql is None:
            raise SchemaError("v3スキーマが正規の定義と一致しません。")
        actual[key] = sql
    if actual.keys() != expected.keys() or any(
            _sql_tokens(actual[name]) != _sql_tokens(statement) for name, statement in expected.items()):
        raise SchemaError("v3スキーマが正規の定義と一致しません。")


def _validate_v4_schema(connection):
    expected = dict(schema_definitions(V4_SCHEMA_VERSION))
    actual = {}
    for kind, name, table, sql in _objects(connection):
        key = name.translate(_SQL_CASE)
        if key not in expected and (kind == "view" or (
                kind == "index" and table.translate(_SQL_CASE) in _V1_TABLES)):
            continue
        if key in actual or sql is None:
            raise SchemaError("v4スキーマが正規の定義と一致しません。")
        actual[key] = sql
    if actual.keys() != expected.keys() or any(
            _sql_tokens(actual[name]) != _sql_tokens(sql) for name, sql in expected.items()):
        raise SchemaError("v4スキーマが正規の定義と一致しません。")


def validate_lifecycle_history(connection):
    """Strict stock/cancellation validation shared by v4 backup and migration."""
    import v4_schema
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SchemaError("在庫履歴の外部キー参照が不正です。")
    try:
        v4_schema.validate_history(connection)
    except ValueError as exc:
        raise SchemaError(str(exc)) from exc


def validate_schema(connection: sqlite3.Connection) -> int:
    """Inspect main on a standard application connection, without writing."""
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN").close()
    try:
        version = _version(connection)
        if version == SCHEMA_VERSION:
            _classify(connection)
        elif version == V2_SCHEMA_VERSION:
            _validate_v2_schema(connection)
        elif version == V3_SCHEMA_VERSION:
            _validate_v3_schema(connection)
        elif version == V4_SCHEMA_VERSION:
            _validate_v4_schema(connection)
        else:
            raise UnsupportedSchemaError(f"未対応のDBバージョンです: {version}")
        return version
    finally:
        if owns_transaction and connection.in_transaction:
            connection.execute("ROLLBACK").close()


def create_v2_database(db_path: str | Path) -> None:
    """Create v2 at an unused absolute path in an application-owned directory."""
    path = Path(db_path)
    if not path.is_absolute():
        raise SchemaError("v2新規DBには未使用の絶対パスを指定してください。")
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise SchemaError("v2の生成先にWAL・SHM・journalがあります。別の未使用パスを指定してください。")
    with path.open("xb"):
        pass

    connection = _connect(path, "rw")
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if _version(connection) != 0 or _objects(connection):
                raise SchemaError("v2の生成先が空DBではありません。")
            for _, statement in schema_definitions(V2_SCHEMA_VERSION):
                connection.execute(statement)
            connection.execute(f"PRAGMA main.user_version = {V2_SCHEMA_VERSION}")
            validate_schema(connection)
    finally:
        connection.close()


def create_v3_database(db_path: str | Path) -> None:
    """Explicit creation at a new absolute path; never upgrade an existing file."""
    path = Path(db_path)
    if not path.is_absolute():
        raise SchemaError("v3新規DBには未使用の絶対パスを指定してください。")
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise SchemaError("v3の生成先にWAL・SHM・journalがあります。")
    with path.open("xb"):
        pass
    with closing(_connect(path, "rw")) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        for _, statement in schema_definitions(V3_SCHEMA_VERSION):
            connection.execute(statement)
        connection.execute(f"PRAGMA main.user_version = {V3_SCHEMA_VERSION}")
        validate_schema(connection)


def create_v4_database(db_path: str | Path, *, demo=False) -> None:
    """Create only at a new path. Existing files are never opened or upgraded."""
    path = Path(db_path)
    if not path.is_absolute():
        raise SchemaError("v4新規DBには未使用の絶対パスを指定してください。")
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise SchemaError("v4の生成先にWAL・SHM・journalがあります。")
    with path.open("xb"):
        pass
    with closing(_connect(path, "rw")) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        for _, statement in schema_definitions(V4_SCHEMA_VERSION):
            connection.execute(statement)
        if demo:
            connection.execute(f"PRAGMA main.application_id = {demo_paths.APP_ID}")
        connection.execute(f"PRAGMA main.user_version = {V4_SCHEMA_VERSION}")
        validate_schema(connection)
        validate_lifecycle_history(connection)
