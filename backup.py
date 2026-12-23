"""Verified SQLite snapshots and per-database backup state, without DB writes.

The database schema remains owned by schema.py.  Importing this module and
constructing a manager never opens a database or creates files.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
from time import monotonic
import uuid

import demo_paths
import schema


APP_DIRECTORY = demo_paths.DIRECTORY
STATE_FILENAME = "backup-state.json"


class BackupValidationError(schema.SchemaError):
    """A copy completed, but its independently checked content was invalid."""


class _BackupSourceError(ValueError):
    """Source preflight failed; do not write shared backup state."""


@dataclass(frozen=True)
class BackupResult:
    success: bool
    stage: str
    message: str
    path: Path | None = None
    created_at: str | None = None
    skipped: bool = False
    secondary_error: str | None = None  # Legacy result layout; no secondary copy runs.
    state_error: str | None = None
    warning: str | None = None


def _now() -> datetime:
    return datetime.now(schema.JST)


def database_identifier(db_path: str | Path) -> str:
    """Use the canonical absolute path, including its Windows case semantics."""
    canonical = os.path.normcase(str(Path(db_path).resolve()))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _application_directory() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = (Path(base) if base else Path.home() / "AppData" / "Local")
    root = root / APP_DIRECTORY
    # The default must never silently put operational backups in this checkout
    # or a common synchronization folder. Explicit paths remain user settings.
    resolved = root.resolve()
    source_directory = Path(__file__).resolve().parent
    if resolved == source_directory or source_directory in resolved.parents:
        raise ValueError("既定のバックアップ先がソースコードフォルダ内です。保存先を指定してください。")
    if any(part.lower() in {".git", "dropbox", "google drive", "icloudrive"}
           or part.lower().startswith("onedrive") for part in resolved.parts):
        raise ValueError("既定のバックアップ先が同期・Git管理領域です。保存先を指定してください。")
    return root.absolute()


def default_backup_root() -> Path:
    return _application_directory() / "backups"


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) &
                getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _plain_path(path: Path) -> Path:
    """Reject links/junctions in the complete path before managed I/O."""
    absolute = Path(os.path.abspath(path))
    for component in (absolute, *absolute.parents):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or _is_reparse(info):
            raise ValueError("バックアップ管理領域にリンク・ジャンクションは使用できません。")
    return absolute


def _directory(path: Path) -> Path:
    path = _plain_path(path)
    path.mkdir(parents=True, exist_ok=True)
    _plain_path(path)
    if not path.is_dir():
        raise ValueError("バックアップ先がディレクトリではありません。")
    return path


def _json_value(value):
    if isinstance(value, bytes):
        return {"sqlite_blob_hex": value.hex()}
    return value


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def snapshot_connection(connection: sqlite3.Connection) -> dict:
    """Validate and fingerprint the caller's existing read transaction.

    Caller must BEGIN before this call and keep that read transaction open
    through Backup API acquisition. Python integers avoid ledger SUM overflow.
    All business tables/columns are discovered, rather than freezing a second
    version of the schema here.
    """
    if not connection.in_transaction:
        raise ValueError("スナップショット検証には読取トランザクションが必要です。")
    if schema._classify(connection) != "current":
        raise schema.MigrationRequiredError("現在のDBスキーマではありません。自動移行は行いません。")
    schema._integrity_check(connection)
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise schema.SchemaError("バックアップ検証: 外部キー整合性に問題があります。")
    if schema._version(connection) == schema.V4_SCHEMA_VERSION:
        schema.validate_lifecycle_history(connection)

    products = [list(row) for row in connection.execute(
        "SELECT code, name, case_size, reorder_point, stock FROM products ORDER BY code")]
    balances = {row[0]: 0 for row in products}
    for product_code, delta in connection.execute(
            "SELECT product_code, quantity_delta FROM stock_movements"):
        if product_code not in balances:
            raise schema.SchemaError("バックアップ検証: 履歴の商品がありません。")
        balances[product_code] += delta
    if any(balances[row[0]] != row[4] for row in products):
        raise schema.SchemaError("バックアップ検証: 商品在庫と在庫履歴合計が一致しません。")

    digest = hashlib.sha256()

    def add(value):
        digest.update(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"), default=_json_value).encode("utf-8"))
        digest.update(b"\n")

    objects = schema._objects(connection)
    add([(kind, name, table, schema._sql_tokens(sql) if sql is not None else None)
         for kind, name, table, sql in objects])
    tables = [row[1] for row in objects if row[0] == "table"]
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
        tables.append("sqlite_sequence")
    counts = {}
    for table in sorted(tables):
        columns = connection.execute(f"PRAGMA table_info({_quote(table)})").fetchall()
        keys = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
        order = ", ".join(_quote(key) for key in keys) if keys else "rowid"
        add([table, [row[1] for row in columns]])
        count = 0
        for row in connection.execute(f"SELECT * FROM {_quote(table)} ORDER BY {order}"):
            add(list(row))
            count += 1
        counts[table.translate(schema._SQL_CASE)] = count
    return {
        "version": schema._version(connection),
        "products": products,
        "revision_max": connection.execute("SELECT COALESCE(MAX(id), 0) FROM product_revisions").fetchone()[0],
        "movement_max": connection.execute("SELECT COALESCE(MAX(id), 0) FROM stock_movements").fetchone()[0],
        "history_counts": {table: counts[table] for table in
                           ("product_revisions", "stock_movements")},
        "digest": digest.hexdigest(),
    }


def validate_database(path: str | Path) -> dict:
    """Read-only validation, never initialization, migration, or repair."""
    connection = schema._connect(Path(path), "ro")
    try:
        connection.execute("BEGIN")
        return snapshot_connection(connection)
    finally:
        connection.rollback()
        connection.close()


def _identity(path: Path) -> tuple:
    info = path.lstat()
    return info.st_dev, info.st_ino


def _single_link_database(path: Path, expected: tuple | None = None) -> tuple:
    """Reject aliases without changing the existing path-based DB identifier."""
    try:
        info = path.stat()
    except OSError as exc:
        raise _BackupSourceError(
            f"DBファイルのハードリンク数を確認できないため、バックアップを実行できません: {exc}") from exc
    links = getattr(info, "st_nlink", None)
    if not stat.S_ISREG(info.st_mode) or type(links) is not int or links < 1:
        raise _BackupSourceError(
            "DBファイルの種類・ハードリンク数を安全に確認できないため、バックアップを実行できません。")
    if links > 1:
        raise _BackupSourceError(
            "DBファイルに別名（ハードリンク）があるため、バックアップを実行できません。")
    identity = info.st_dev, info.st_ino
    if expected is not None and identity != expected:
        raise _BackupSourceError("DBファイルの実体が変わったため、バックアップを実行できません。")
    return identity


def _remove_owned(path: Path, identity: tuple | None) -> None:
    """Only remove the regular file this operation created, without links."""
    try:
        _plain_path(path)
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and identity == (info.st_dev, info.st_ino):
            path.unlink()
    except (OSError, ValueError):
        pass


def copy_snapshot(source_connection: sqlite3.Connection, destination_path: str | Path,
                  *, expected: dict | None = None) -> dict:
    """Acquire a pinned snapshot into a new file and verify through a second ro handle.

    The caller owns the source BEGIN/rollback/close. The destination must not
    exist; an unsuccessful copy removes only the file created by this call.
    """
    expected = snapshot_connection(source_connection) if expected is None else expected
    path = _plain_path(Path(destination_path))
    identity = None
    destination = None
    try:
        with path.open("xb"):
            pass
        identity = _identity(path)
        destination = schema._connect(path, "rw")
        deadline = monotonic() + schema.BUSY_TIMEOUT_MS / 1000

        def progress(status, _remaining, _total):
            if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and monotonic() >= deadline:
                raise schema.DatabaseBusyError(schema.DB_BUSY_MESSAGE)

        source_connection.backup(destination, pages=256, progress=progress, sleep=0.01)
        # This is a new private destination. SQLite, rather than file operations,
        # makes it a self-contained rollback-journal snapshot even for WAL input.
        destination.execute("PRAGMA journal_mode = DELETE")
        destination.close()
        destination = None
        try:
            actual = validate_database(path)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise BackupValidationError(f"バックアップの独立検証に失敗しました: {exc}") from exc
        if actual != expected:
            raise BackupValidationError("バックアップ検証: 取得したスナップショットと内容が一致しません。")
        return expected
    except Exception:
        if destination is not None:
            destination.close()
        _remove_owned(path, identity)
        raise


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _publish_no_replace(source: Path, destination: Path) -> None:
    # Windows rename fails if destination exists. POSIX rename overwrites, so
    # use an exclusive hard link there. Both publish a fully closed file.
    if os.name == "nt":
        os.rename(source, destination)
    else:
        os.link(source, destination)


def _mutex_api():
    if os.name != "nt":
        raise OSError("Windowsのプロセス間排他APIを使用できません。")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    api.CreateMutexW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    for name in ("ReleaseMutex", "CloseHandle"):
        function = getattr(api, name)
        function.argtypes = (wintypes.HANDLE,)
        function.restype = wintypes.BOOL
    return api


class _DatabaseMutex:
    # Windows mutexes allow recursive ownership on the same thread. Refuse it
    # across separate Managers too; each operation must have exclusive ownership.
    _guard = threading.Lock()
    _held = set()

    def __init__(self, db_id):
        self.db_id = db_id
        self.api = _mutex_api()
        self.handle = self.api.CreateMutexW(None, False, f"Global\\{APP_DIRECTORY}.Backup.{db_id}")
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.owned = False
        self.abandoned = False
        self.thread_id = None

    def acquire(self):
        with self._guard:
            if self.db_id in self._held:
                return False
            self._held.add(self.db_id)
        try:
            result = self.api.WaitForSingleObject(self.handle, 0)
            if result == 0x102:  # WAIT_TIMEOUT: never wait for another process.
                return False
            if result not in (0, 0x80):  # WAIT_OBJECT_0 / WAIT_ABANDONED
                raise ctypes.WinError(ctypes.get_last_error())
            self.owned = True
            self.abandoned = result == 0x80
            self.thread_id = threading.get_ident()
            return True
        finally:
            if not self.owned:
                with self._guard:
                    self._held.discard(self.db_id)

    def close(self):
        error = None
        if self.owned:
            if self.thread_id != threading.get_ident():
                raise RuntimeError("mutexは所有スレッドで解放してください。")
            released = self.api.ReleaseMutex(self.handle)
            if not released:
                error = ctypes.WinError(ctypes.get_last_error())
            self.owned = False
            if released:
                with self._guard:
                    self._held.discard(self.db_id)
        if self.handle:
            if not self.api.CloseHandle(self.handle) and error is None:
                error = ctypes.WinError(ctypes.get_last_error())
            self.handle = None
        if error is not None:
            raise error


class BackupManager:
    def __init__(self, db_path: str | Path, backup_root: str | Path | None = None,
                 secondary_root: str | Path | None = None,
                 *, state_root: str | Path | None = None):
        if secondary_root is not None:
            raise ValueError("第2保存先の自動コピーは廃止されました。PC内バックアップのみ対応しています。")
        self.db_path = Path(db_path).resolve()
        self.db_id = database_identifier(self.db_path)
        # Retain the full ID in state; shorter independent namespace/name
        # prefixes avoid Windows MAX_PATH failures from repeating 64 hex twice.
        self._directory_name = "db-" + self.db_id[:32]
        self._filename_id = self.db_id[:16]
        self.backup_root = Path(backup_root).absolute() if backup_root is not None else default_backup_root()
        self.directory = self.backup_root / self._directory_name
        self.state_root = Path(state_root).absolute() if state_root is not None else _application_directory() / "backup-status"
        self.state_directory = self.state_root / ("db-" + self.db_id)
        self.state_path = self.state_directory / STATE_FILENAME
        self._lock = threading.Lock()
        self._state = {}
        self._state_warning = None
        self._not_performed = None
        self._volatile_success = None
        self._pattern = re.compile(r"^" + re.escape(demo_paths.BACKUP_PREFIX + self._filename_id) +
                                   r"-(auto|manual)-(\d{8}T\d{12})-([0-9a-f]{32})\.sqlite3$")
        self._load_state()

    def _load_state(self):
        self._state = {}
        self._state_warning = None
        try:
            _plain_path(self.state_path)
            if not self.state_path.exists():
                return
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("db_id") != self.db_id:
                raise ValueError("DB識別子が一致しません。")
            revision = value.get("revision", 0)
            if type(revision) is not int or revision < 0:
                raise ValueError("状態リビジョンが不正です。")
            for name in ("last_success", "last_attempt", "last_auto"):
                if name in value and not isinstance(value[name], dict):
                    raise ValueError("状態ファイルの形式が不正です。")
            previous = value.get("last_success")
            if previous is not None:
                if (not isinstance(previous.get("path"), str) or
                        not isinstance(previous.get("created_at"), str) or
                        not isinstance(previous.get("snapshot"), dict) or
                        not isinstance(previous.get("sha256"), str)):
                    raise ValueError("成功記録の形式が不正です。")
                created = datetime.fromisoformat(previous["created_at"])
                if created.tzinfo is None:
                    raise ValueError("成功記録の日時にタイムゾーンがありません。")
            for name in ("last_attempt", "last_auto"):
                attempt = value.get(name)
                if attempt is not None and (
                        not isinstance(attempt.get("success"), bool) or
                        not isinstance(attempt.get("message"), str) or
                        (attempt.get("secondary_error") is not None and
                         not isinstance(attempt["secondary_error"], str)) or
                        (attempt.get("cleanup_error") is not None and
                         not isinstance(attempt["cleanup_error"], str))):
                    raise ValueError("実行記録の形式が不正です。")
            self._state = value
            self._state_warning = None
        except (OSError, ValueError, TypeError) as exc:
            self._state_warning = f"バックアップ状態を読み込めません: {exc}"
            self._state = {}

    def _save_state(self):
        # run() owns the database mutex across reload and this atomic update.
        # Increment only the durable revision, not failed save attempts.
        value = dict(self._state, revision=self._state.get("revision", 0) + 1)
        _directory(self.state_directory)
        _plain_path(self.state_path)
        temporary = self.state_directory / (".state-" + uuid.uuid4().hex + ".json")
        identity = None
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                identity = _identity(temporary)
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            _plain_path(self.state_path)
            os.replace(temporary, self.state_path)
            self._state = value
            self._state_warning = None
        finally:
            _remove_owned(temporary, identity)

    def _managed_file(self, path: Path) -> bool:
        try:
            _plain_path(self.directory)
            _plain_path(path)
            return (path.parent.absolute() == self.directory.absolute() and
                    bool(self._pattern.fullmatch(path.name)) and
                    stat.S_ISREG(path.lstat().st_mode))
        except (OSError, ValueError):
            return False

    def _previous(self, snapshot: dict) -> dict | None:
        previous = self._state.get("last_success")
        attempt = self._state.get("last_attempt", {})
        if (not attempt.get("success") or
                attempt.get("cleanup_error") or
                self._state.get("last_auto", {}).get("cleanup_error") or
                not isinstance(previous, dict)):
            return None
        if previous.get("snapshot") != snapshot:
            return None
        path = Path(previous.get("path", ""))
        if not self._managed_file(path):
            return None
        try:
            if validate_database(path) == snapshot and file_sha256(path) == previous.get("sha256"):
                return previous
        except (OSError, ValueError, sqlite3.Error):
            pass
        return None

    @staticmethod
    def _retention_identity(path: Path) -> tuple:
        _plain_path(path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("整理対象が通常ファイルではありません。")
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    @staticmethod
    def _write_audit(stream, record: dict) -> None:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())

    def _prune(self, now: datetime, protected: Path, *,
               previous_success_at: str | None = None) -> list[str]:
        """Called only after a new verified primary backup has been published."""
        _plain_path(self.directory)
        judged = _now().astimezone(schema.JST)
        comparisons = [now.astimezone(schema.JST)]
        previous_success_at = (previous_success_at if previous_success_at is not None else
                               self._state.get("last_success", {}).get("created_at"))
        if previous_success_at is not None:
            previous = datetime.fromisoformat(previous_success_at)
            if previous.tzinfo is None:
                raise ValueError("前回成功日時にタイムゾーンがありません。整理を見送ります。")
            comparisons.append(previous.astimezone(schema.JST))
        if any(judged < comparison for comparison in comparisons):
            return ["時計の逆行を観測したため、世代整理を見送りました。"]
        today = judged.date()
        groups = {}
        for path in self.directory.iterdir():
            match = self._pattern.fullmatch(path.name)
            if not match or match[1] != "auto" or not self._managed_file(path):
                continue
            try:
                created = datetime.strptime(match[2], "%Y%m%dT%H%M%S%f").replace(tzinfo=schema.JST)
            except ValueError:
                continue
            # Unknown future-dated files are not deletion candidates.
            if created > judged:
                continue
            groups.setdefault(created.date(), []).append((created, path.name, path))
        keep = {protected}
        for day, entries in groups.items():
            entries.sort(reverse=True)
            limit = 10 if day == today else (1 if today - timedelta(days=60) <= day < today else 0)
            # Publication must survive a clock rollback or equal timestamps,
            # without retaining an eleventh daily file due to UUID ordering.
            contains_protected = any(entry[2] == protected for entry in entries)
            remaining = [entry for entry in entries if entry[2] != protected]
            keep.update(entry[2] for entry in remaining[:max(0, limit - int(contains_protected))])
        candidates = []
        for day, entries in groups.items():
            for _, _, path in entries:
                if path in keep:
                    continue
                reason = ("expired_60_days" if day < today - timedelta(days=60) else
                          "daily_limit_10" if day == today else "daily_limit_1")
                candidates.append({"path": str(path), "reason": reason,
                                   "identity": self._retention_identity(path)})
        if not candidates:
            return []
        protected_identity = self._retention_identity(protected)
        run_id = uuid.uuid4().hex
        audit = self.directory / ("retention-audit-" + run_id + ".jsonl")
        errors = []
        try:
            _plain_path(audit)
            # Exclusive creation keeps previous evidence intact on a collision.
            with audit.open("x", encoding="utf-8") as stream:
                self._write_audit(stream, {"event": "plan", "run_id": run_id,
                                          "db_id": self.db_id, "judged_at": judged.isoformat(),
                                          "targets": candidates})
                for candidate in candidates:
                    path = Path(candidate["path"])
                    status, error = "deleted", None
                    stop = False
                    try:
                        if (not self._managed_file(protected) or
                                self._retention_identity(protected) != protected_identity):
                            stop = True
                            raise ValueError("新しい正常バックアップを確認できないため整理を中止しました。")
                        if (not self._managed_file(path) or
                                self._retention_identity(path) != candidate["identity"]):
                            raise ValueError("整理対象の実体が変わったため削除しません。")
                        path.unlink()
                    except (OSError, ValueError) as exc:
                        status, error = "failed", str(exc)
                        errors.append(error)
                    # A failed durable result write stops every remaining deletion.
                    self._write_audit(stream, {"event": "result", "run_id": run_id,
                                              "path": str(path), "status": status,
                                              "error": error})
                    if stop:
                        break
        except (OSError, ValueError) as exc:
            errors.append(f"削除監査の記録に失敗したため整理を中止しました: {exc}")
        return errors

    def run(self, *, manual: bool = False, trigger: str = "startup") -> BackupResult:
        if not self._lock.acquire(blocking=False):
            self._not_performed = (manual, "バックアップは処理中のため未実施です。")
            return BackupResult(False, "busy", self._not_performed[1])
        source = None
        mutex = None
        temporary = None
        temporary_identity = None
        completed_result = None
        stage = "creation"
        moment = _now()
        attempted_at = moment.isoformat(timespec="microseconds")
        try:
            source_identity = _single_link_database(self.db_path)
            try:
                mutex = _DatabaseMutex(self.db_id)
                acquired = mutex.acquire()
            except OSError as exc:
                self._not_performed = (manual, f"バックアップ未実施: 排他を取得できません: {exc}")
                return BackupResult(False, "mutex", self._not_performed[1])
            if not acquired:
                self._not_performed = (manual, "バックアップ未実施: 別のアプリがバックアップ中です。")
                return BackupResult(False, "busy", self._not_performed[1])
            _single_link_database(self.db_path, source_identity)
            # All shared management I/O, including reloading stale state, is
            # inside ownership. Acquisition failure never writes failure state.
            self._load_state()
            if self._volatile_success is not None:
                # A cache is valid only against the exact durable revision
                # from which it was produced. Wall-clock order is irrelevant.
                if (self._state_warning is None and
                        self._state.get("revision", 0) == self._volatile_success["revision"]):
                    self._state.update(self._volatile_success["records"])
                else:
                    self._volatile_success = None
            if "legacy_secondary" not in self._state:
                legacy = {key: value.copy() for key, value in self._state.items()
                          if isinstance(value, dict) and value.get("secondary_error") is not None}
                if legacy:
                    self._state["legacy_secondary"] = legacy
            previous_success_at = self._state.get("last_success", {}).get("created_at")
            if self.directory.resolve() == self.db_path.parent.resolve():
                raise ValueError("バックアップ先はDB本体と別ディレクトリにしてください。")
            source = schema._connect(self.db_path, "ro")
            source.execute("BEGIN")
            stage = "validation"
            snapshot = snapshot_connection(source)
            # Recheck after opening the read transaction, before managed writes.
            _single_link_database(self.db_path, source_identity)
            self._not_performed = None
            stage = "creation"
            _directory(self.directory)
            stage = "validation"
            previous = None if manual or mutex.abandoned else self._previous(snapshot)
            skipped = previous is not None
            if skipped:
                path = Path(previous["path"])
                created_at = previous["created_at"]
            else:
                kind = "manual" if manual else "auto"
                identifier = uuid.uuid4().hex
                path = self.directory / (f"{demo_paths.BACKUP_PREFIX}{self._filename_id}-{kind}-"
                                         f"{moment.strftime('%Y%m%dT%H%M%S%f')}-{identifier}.sqlite3")
                temporary = self.directory / (".pending-" + identifier + ".sqlite3")
                stage = "creation"
                # copy_snapshot validates against this same pinned transaction.
                # Distinguish validation failures from connection/copy failures.
                try:
                    copy_snapshot(source, temporary, expected=snapshot)
                except BackupValidationError:
                    stage = "validation"
                    raise
                temporary_identity = _identity(temporary)
                _plain_path(path)
                _publish_no_replace(temporary, path)
                _remove_owned(temporary, temporary_identity)
                temporary = None
                created_at = attempted_at
                self._state["last_success"] = {
                    "path": str(path), "created_at": created_at,
                    "snapshot": snapshot, "sha256": file_sha256(path),
                }
            source.rollback()
            source.close()
            source = None
            secondary_error = None
            message = ("変更がないため作成を省略しました。検証済みバックアップで保護されています。"
                       if skipped else "バックアップの作成・検証が完了しました。")
            cleanup_errors = []
            if mutex.abandoned:
                cleanup_errors = ["前のプロセスの異常終了を検出したため、世代整理を見送りました。新規バックアップを検証しました。"]
            elif not manual and not skipped:
                try:
                    cleanup_errors = self._prune(moment, path, previous_success_at=previous_success_at)
                except (OSError, ValueError) as exc:
                    cleanup_errors = [str(exc)]
            if cleanup_errors:
                message += " 世代整理に失敗しました: " + "; ".join(cleanup_errors)
            cleanup_error = ("; ".join(cleanup_errors) if cleanup_errors else
                             self._state.get("last_auto", {}).get("cleanup_error") if skipped else None)
            attempt = {"at": attempted_at, "success": True, "trigger": trigger,
                       "skipped": skipped, "message": message,
                       "secondary_error": secondary_error, "cleanup_error": cleanup_error}
            self._state.update(db_id=self.db_id, last_attempt=attempt)
            if not manual:
                self._state["last_auto"] = attempt
            stage = "state"
            try:
                self._save_state()
            except (OSError, ValueError) as exc:
                self._state_warning = f"バックアップ状態の保存に失敗しました: {exc}"
                self._volatile_success = {
                    "revision": self._state.get("revision", 0),
                    "records": {key: self._state[key] for key in ("last_success", "last_attempt", "last_auto") if key in self._state},
                }
                completed_result = BackupResult(True, "state", message + " " + self._state_warning,
                                    path, created_at, skipped, secondary_error, self._state_warning)
                return completed_result
            self._volatile_success = None
            completed_result = BackupResult(True, "complete", message, path, created_at, skipped, secondary_error)
            return completed_result
        except _BackupSourceError as exc:
            self._not_performed = (manual, f"バックアップ未実施: {exc}")
            return BackupResult(False, "source", self._not_performed[1])
        except (OSError, ValueError, sqlite3.Error) as exc:
            message = f"バックアップの{'検証' if stage == 'validation' else '作成'}に失敗しました: {schema.database_error_message(exc)}"
            attempt = {"at": attempted_at, "success": False, "trigger": trigger,
                       "stage": stage, "message": message}
            self._state.update(db_id=self.db_id, last_attempt=attempt)
            if not manual:
                self._state["last_auto"] = attempt
            try:
                self._save_state()
            except (OSError, ValueError) as state_error:
                self._state_warning = f"失敗状態も保存できません: {state_error}"
                message += " " + self._state_warning
            return BackupResult(False, stage, message)
        finally:
            try:
                if source is not None:
                    source.rollback()
                    source.close()
                if temporary is not None:
                    _remove_owned(temporary, temporary_identity)
            finally:
                try:
                    if mutex is not None:
                        mutex.close()
                except OSError as exc:
                    self._state_warning = f"排他の解放に失敗しました。保存結果は最終成功欄を確認してください: {exc}"
                    if completed_result is not None:
                        return replace(completed_result, warning=self._state_warning,
                                       message=completed_result.message + " " + self._state_warning)
                    return BackupResult(False, "mutex", self._state_warning)
                finally:
                    self._lock.release()

    def describe_status(self, *, check_files=True) -> str:
        success = self._state.get("last_success", {})
        last_auto = self._state.get("last_auto", {})
        parts = ["最終成功: " + success.get("created_at", "未作成")]
        if success.get("path"):
            parts.append("保存先: " + success["path"])
        if self._not_performed and not self._not_performed[0]:
            parts.append("自動バックアップ: 未実施")
        elif last_auto:
            result = ("省略（保護確認済み）" if last_auto.get("skipped") else "成功") if last_auto.get("success") else "失敗"
            parts.append("自動バックアップ: " + result)
            if not last_auto.get("success"):
                parts.append("警告: " + last_auto.get("message", "失敗しています。"))
        else:
            parts.append("自動バックアップ: 未実行")
        if self._not_performed:
            parts.append("警告: " + self._not_performed[1])
        attempt = self._state.get("last_attempt", {})
        if attempt.get("success") is False and attempt is not last_auto:
            parts.append("警告: " + attempt.get("message", "前回失敗しています。"))
        cleanup_error = attempt.get("cleanup_error") or last_auto.get("cleanup_error")
        if cleanup_error:
            parts.append("警告: 世代整理に失敗しました: " + cleanup_error)
        created_at = success.get("created_at")
        if created_at:
            try:
                if _now() - datetime.fromisoformat(created_at) >= timedelta(days=3):
                    parts.append("警告: 最後の成功から3日以上経過しています。")
            except (TypeError, ValueError):
                parts.append("警告: 最終成功日時を確認できません。")
            if check_files and not self._managed_file(Path(success.get("path", ""))):
                parts.append("警告: 最後の正常バックアップが見つかりません。")
        else:
            parts.append("警告: 検証済みバックアップがありません。")
        if self._state_warning:
            parts.append("警告: " + self._state_warning)
        return " / ".join(parts)
