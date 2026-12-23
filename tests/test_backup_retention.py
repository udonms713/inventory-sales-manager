"""Retention and durable deletion-audit tests using new temporary databases only."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

import backup
from inventory import InventoryStore
import schema


WORKSPACE = Path(__file__).resolve().parents[1]


class RetentionAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=".test-retention-", dir=WORKSPACE)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "source.sqlite3"
        self.store = InventoryStore(self.database)
        self.addCleanup(self.store.close)
        self.store.add_product("A", "一時商品", 1, 0)
        self.manager = backup.BackupManager(self.database, self.root / "backups",
                                            state_root=self.root / "state")
        self.moment = datetime(2026, 10, 30, 9, tzinfo=schema.JST)
        with patch("backup._now", return_value=self.moment):
            result = self.manager.run(manual=True)
        self.assertTrue(result.success, result.message)
        self.template = result.path
        self.manager._state = {}

    def automatic(self, moment, *, prefix=None):
        path = self.manager.directory / (
            f"inventory-{prefix or self.manager._filename_id}-auto-"
            f"{moment.strftime('%Y%m%dT%H%M%S%f')}-{uuid.uuid4().hex}.sqlite3")
        shutil.copyfile(self.template, path)
        return path

    def prune(self, started=None, judged=None, protected=None, **kwargs):
        started = started or self.moment
        protected = protected or self.automatic(started)
        with patch("backup._now", return_value=judged or started):
            return self.manager._prune(started, protected, **kwargs)

    def audits(self):
        return list(self.manager.directory.glob("retention-audit-*.jsonl"))

    def records(self, path=None):
        return [json.loads(line) for line in (path or self.audits()[0]).read_text(
            encoding="utf-8").splitlines()]

    def test_same_day_ten_future_files_survive_clock_at_nine(self):
        future = [self.automatic(self.moment.replace(hour=hour)) for hour in range(10, 20)]
        protected = self.automatic(self.moment)
        self.assertEqual(self.prune(protected=protected), [])
        self.assertTrue(all(path.exists() for path in future))
        self.assertTrue(protected.exists())

    def test_clock_reverses_during_run_skips_all_deletion(self):
        old = self.automatic(self.moment - timedelta(days=61))
        errors = self.prune(judged=self.moment - timedelta(microseconds=1))
        self.assertTrue(old.exists())
        self.assertTrue(any("見送" in error for error in errors))
        self.assertEqual(self.audits(), [])

    def test_previous_success_later_than_now_skips_all_deletion(self):
        self.manager._state["last_success"] = {"created_at": (
            self.moment + timedelta(hours=1)).isoformat()}
        old = self.automatic(self.moment - timedelta(days=61))
        errors = self.prune()
        self.assertTrue(old.exists())
        self.assertTrue(any("見送" in error for error in errors))

    def test_normal_deletion_has_durable_plan_and_result(self):
        old = self.automatic(self.moment - timedelta(days=61))
        protected = self.automatic(self.moment)
        self.assertEqual(self.prune(protected=protected), [])
        self.assertFalse(old.exists())
        self.assertTrue(protected.exists())
        self.assertEqual(len(self.audits()), 1)
        records = self.records()
        self.assertEqual(records[0]["event"], "plan")
        self.assertEqual(records[0]["db_id"], self.manager.db_id)
        self.assertEqual(records[0]["judged_at"], self.moment.isoformat())
        self.assertEqual(records[0]["targets"][0]["path"], str(old))
        self.assertEqual(records[0]["targets"][0]["reason"], "expired_60_days")
        self.assertEqual(records[1]["event"], "result")
        self.assertEqual(records[1]["status"], "deleted")
        self.assertEqual(records[0]["run_id"], records[1]["run_id"])

    def test_equal_comparisons_and_missing_previous_information_allow_pruning(self):
        for previous in (None, self.moment.isoformat(),
                         self.moment.astimezone(timezone.utc).isoformat()):
            with self.subTest(previous=previous):
                self.manager._state = ({"last_success": {"created_at": previous}}
                                       if previous else {})
                old = self.automatic(self.moment - timedelta(days=61))
                self.assertEqual(self.prune(), [])
                self.assertFalse(old.exists())

    def test_previous_success_explicit_argument_is_compared_after_state_changes(self):
        old = self.automatic(self.moment - timedelta(days=61))
        self.manager._state["last_success"] = {"created_at": self.moment.isoformat()}
        errors = self.prune(previous_success_at=(self.moment + timedelta(hours=1)).isoformat())
        self.assertTrue(old.exists())
        self.assertTrue(any("見送" in error for error in errors))

    def test_jst_midnight_uses_decision_date_and_preserves_future_days(self):
        started = self.moment.replace(hour=23, minute=59, second=59)
        judged = (started + timedelta(seconds=1)).astimezone(timezone.utc)
        same_day = [self.automatic(started - timedelta(minutes=minute)) for minute in range(3)]
        next_day_future = self.automatic(started + timedelta(days=2))
        protected = self.automatic(started)
        self.assertEqual(self.prune(started, judged, protected), [])
        self.assertTrue(protected.exists())
        self.assertFalse(any(path.exists() for path in same_day))
        self.assertTrue(next_day_future.exists())

    def test_normal_ten_per_today_one_per_previous_day_and_sixty_day_boundary(self):
        protected = self.automatic(self.moment)
        today = [self.automatic(self.moment - timedelta(minutes=minute)) for minute in range(1, 13)]
        age60 = [self.automatic(self.moment - timedelta(days=60, hours=hour)) for hour in (0, 1)]
        age61 = self.automatic(self.moment - timedelta(days=61))
        self.assertEqual(self.prune(protected=protected), [])
        self.assertEqual(sum(path.exists() for path in today) + protected.exists(), 10)
        self.assertEqual([path.exists() for path in age60], [True, False])
        self.assertFalse(age61.exists())
        reasons = {target["reason"] for target in self.records()[0]["targets"]}
        self.assertEqual(reasons, {"daily_limit_10", "daily_limit_1", "expired_60_days"})

    def test_manual_other_database_unknown_and_existing_audit_are_never_targets(self):
        other = self.automatic(self.moment - timedelta(days=90), prefix="f" * 16)
        unknown = self.manager.directory / "unknown.sqlite3"
        unknown.write_bytes(b"unmanaged")
        existing_audit = self.manager.directory / "retention-audit-existing.jsonl"
        existing_audit.write_bytes(b"existing audit")
        before = {path: path.read_bytes() for path in
                  (self.template, other, unknown, existing_audit)}
        old = self.automatic(self.moment - timedelta(days=90))
        self.assertEqual(self.prune(), [])
        self.assertFalse(old.exists())
        self.assertTrue(all(path.read_bytes() == content for path, content in before.items()))
        self.assertEqual(len(self.audits()), 2)

    def test_no_candidates_creates_no_audit_file(self):
        self.assertEqual(self.prune(), [])
        self.assertEqual(self.audits(), [])

    def test_audit_creation_failure_prevents_all_deletions(self):
        old = self.automatic(self.moment - timedelta(days=61))
        with patch.object(Path, "open", side_effect=PermissionError("audit denied")):
            errors = self.prune()
        self.assertTrue(old.exists())
        self.assertIn("audit denied", ";".join(errors))

    def test_audit_filename_collision_never_overwrites_evidence_or_deletes(self):
        old = self.automatic(self.moment - timedelta(days=61))
        identifier = uuid.UUID(int=1)
        existing = self.manager.directory / f"retention-audit-{identifier.hex}.jsonl"
        existing.write_bytes(b"preserved evidence")
        protected = self.automatic(self.moment)
        with patch("backup.uuid.uuid4", return_value=identifier):
            errors = self.prune(protected=protected)
        self.assertTrue(errors)
        self.assertTrue(old.exists())
        self.assertEqual(existing.read_bytes(), b"preserved evidence")

    def test_predelete_fsync_failure_prevents_all_deletions(self):
        old = self.automatic(self.moment - timedelta(days=61))
        with patch("backup.os.fsync", side_effect=OSError("pre fsync failed")):
            errors = self.prune()
        self.assertTrue(old.exists())
        self.assertIn("pre fsync failed", ";".join(errors))

    def test_predelete_flush_failure_prevents_all_deletions(self):
        old = self.automatic(self.moment - timedelta(days=61))
        protected = self.automatic(self.moment)
        original_open = Path.open

        class FlushFailure:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def write(self, value):
                return self.stream.write(value)

            def flush(self):
                raise OSError("audit flush failed")

        def opening(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            return FlushFailure(stream) if path.suffix == ".jsonl" else stream

        with patch.object(Path, "open", opening):
            errors = self.prune(protected=protected)
        self.assertTrue(old.exists())
        self.assertIn("audit flush failed", ";".join(errors))

    def test_plan_is_fsynced_before_first_delete_and_each_result_is_fsynced(self):
        old = self.automatic(self.moment - timedelta(days=61))
        real_unlink = Path.unlink
        calls = []

        def unlink(path, *args, **kwargs):
            if path == old:
                self.assertEqual(calls, ["fsync"])
                self.assertEqual(self.records()[0]["targets"][0]["path"], str(old))
                calls.append("delete")
            return real_unlink(path, *args, **kwargs)

        with patch("backup.os.fsync", side_effect=lambda _fd: calls.append("fsync")), \
                patch.object(Path, "unlink", unlink):
            self.assertEqual(self.prune(), [])
        self.assertEqual(calls, ["fsync", "delete", "fsync"])

    def test_result_fsync_failure_stops_remaining_deletions(self):
        old = [self.automatic(self.moment - timedelta(days=age)) for age in (61, 62, 63)]
        with patch("backup.os.fsync", side_effect=[None, OSError("result fsync failed")]):
            errors = self.prune()
        self.assertEqual(sum(path.exists() for path in old), 2)
        self.assertIn("result fsync failed", ";".join(errors))

    def test_result_write_failure_stops_remaining_deletions(self):
        old = [self.automatic(self.moment - timedelta(days=age)) for age in (61, 62, 63)]
        real_write = self.manager._write_audit

        def write(stream, record):
            if record["event"] == "result":
                raise OSError("result write failed")
            real_write(stream, record)

        with patch.object(self.manager, "_write_audit", side_effect=write):
            errors = self.prune()
        self.assertEqual(sum(path.exists() for path in old), 2)
        self.assertEqual(len(self.records()), 1)
        self.assertIn("result write failed", ";".join(errors))

    def test_delete_failure_is_recorded_and_does_not_remove_good_backup(self):
        old = self.automatic(self.moment - timedelta(days=61))
        protected = self.automatic(self.moment)
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == old:
                raise PermissionError("delete denied")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            errors = self.prune(protected=protected)
        self.assertTrue(old.exists())
        self.assertTrue(protected.exists())
        self.assertIn("delete denied", ";".join(errors))
        self.assertEqual(self.records()[1]["status"], "failed")

    def test_target_replaced_after_plan_is_not_deleted(self):
        old = self.automatic(self.moment - timedelta(days=61))
        real_write = self.manager._write_audit

        def write(stream, record):
            real_write(stream, record)
            if record["event"] == "plan":
                old.rename(old.with_suffix(".replaced"))
                old.write_bytes(b"replacement")

        with patch.object(self.manager, "_write_audit", side_effect=write):
            errors = self.prune()
        self.assertEqual(old.read_bytes(), b"replacement")
        self.assertTrue(any("実体" in error for error in errors))
        self.assertEqual(self.records()[1]["status"], "failed")

    def test_changed_protected_backup_stops_all_deletions(self):
        old = [self.automatic(self.moment - timedelta(days=age)) for age in (61, 62)]
        protected = self.automatic(self.moment)
        real_write = self.manager._write_audit

        def write(stream, record):
            real_write(stream, record)
            if record["event"] == "plan":
                protected.rename(protected.with_suffix(".replaced"))
                protected.write_bytes(b"replacement")

        with patch.object(self.manager, "_write_audit", side_effect=write):
            errors = self.prune(protected=protected)
        self.assertTrue(all(path.exists() for path in old))
        self.assertTrue(any("正常バックアップ" in error for error in errors))

    def crash_during_audit(self, event):
        old = [self.automatic(self.moment - timedelta(days=age)) for age in (61, 62, 63)]
        protected = self.automatic(self.moment)
        code = """
import os, sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
import backup
manager = backup.BackupManager(sys.argv[1], sys.argv[2], state_root=sys.argv[3])
moment = datetime.fromisoformat(sys.argv[4])
real_write = manager._write_audit
def write(stream, record):
    if sys.argv[6] == 'result' and record['event'] == 'result':
        os._exit(29)
    real_write(stream, record)
    if sys.argv[6] == 'plan' and record['event'] == 'plan':
        os._exit(29)
manager._write_audit = write
with patch('backup._now', return_value=moment):
    manager._prune(moment, Path(sys.argv[5]))
"""
        child = subprocess.run([sys.executable, "-B", "-c", code, str(self.database),
                                str(self.root / "backups"), str(self.root / "state"),
                                self.moment.isoformat(), str(protected), event],
                               cwd=WORKSPACE, capture_output=True, text=True, timeout=20)
        self.assertEqual(child.returncode, 29, child.stderr)
        self.assertEqual(sum(path.exists() for path in old), 3 if event == "plan" else 2)
        first_audit = self.audits()[0]
        original_evidence = first_audit.read_bytes()
        self.assertEqual(len(self.records(first_audit)), 1)
        self.assertEqual(self.prune(protected=protected), [])
        self.assertFalse(any(path.exists() for path in old))
        self.assertTrue(protected.exists())
        self.assertEqual(first_audit.read_bytes(), original_evidence)
        self.assertEqual(len(self.audits()), 2)

    def test_child_exit_after_durable_plan_keeps_all_then_retry_creates_new_audit(self):
        self.crash_during_audit("plan")

    def test_child_exit_after_delete_preserves_plan_and_remaining_then_retry_recovers(self):
        self.crash_during_audit("result")

    def test_audit_failure_preserves_primary_success_and_warns_after_restart(self):
        old = self.automatic(self.moment - timedelta(days=61))
        self.store.receive("A", 0, 1)
        with patch("backup._now", return_value=self.moment), \
                patch.object(self.manager, "_write_audit", side_effect=OSError("audit failed")):
            result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertTrue(result.path.exists())
        self.assertTrue(old.exists())
        restarted = backup.BackupManager(self.database, self.root / "backups",
                                          state_root=self.root / "state")
        self.assertIn("audit failed", restarted.describe_status())
        self.assertEqual(restarted._state["last_success"]["path"], str(result.path))

    def test_clock_skip_preserves_success_then_later_retry_cleans(self):
        old = self.automatic(self.moment - timedelta(days=61))
        self.store.receive("A", 0, 1)
        with patch("backup._now", side_effect=[self.moment, self.moment - timedelta(seconds=1)]):
            result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertTrue(result.path.exists())
        self.assertTrue(old.exists())
        self.assertIn("見送", result.message)
        self.assertTrue(self.manager._state["last_attempt"]["success"])
        with patch("backup._now", return_value=self.moment + timedelta(hours=1)):
            result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertFalse(result.skipped)
        self.assertFalse(old.exists())

    def test_run_uses_previous_success_before_replacing_state(self):
        previous = self.moment + timedelta(hours=1)
        self.manager._state = json.loads(self.manager.state_path.read_text(encoding="utf-8"))
        self.manager._state["last_success"]["created_at"] = previous.isoformat()
        self.manager._save_state()
        old = self.automatic(self.moment - timedelta(days=61))
        self.store.receive("A", 0, 1)
        with patch("backup._now", return_value=self.moment):
            result = self.manager.run()
        self.assertTrue(result.success, result.message)
        self.assertTrue(old.exists())
        self.assertIn("見送", result.message)


if __name__ == "__main__":
    unittest.main()
