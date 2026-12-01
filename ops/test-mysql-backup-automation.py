"""Exercise the automatic backup with synthetic dumps and a mock AWS CLI."""

from contextlib import nullcontext
import os
import io
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import mysql_backup as backup
import mysql_backup_automation as automatic


SQL_DUMP = "SELECT 1;\n-- Dump completed on synthetic"
DUMP = [sys.executable, "-c", f"print({SQL_DUMP!r})"]


class AutomationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.output, self.state = root / "backups", root / "state"
        self.state.mkdir()
        self.now = 1_800_000_000
        self.objects = {}
        self.calls = []
        self.failure = None
        self.corrupt = None
        self.bundle = backup.create_backup(self.output, DUMP)

    def cli(self, command, **kwargs):
        operation = command[4]
        key = command[command.index("--key") + 1]
        self.assertEqual(command[command.index("--bucket") + 1], automatic.BUCKET)
        self.assertEqual((kwargs["stderr"], kwargs["stdout"]), (subprocess.DEVNULL, subprocess.DEVNULL))
        self.assertTrue(key.startswith(f"mysql/{self.bundle.name}/"))
        self.calls.append((operation, key.rsplit("/", 1)[1]))
        if self.failure and self.failure[:2] == self.calls[-1]:
            return subprocess.CompletedProcess(command, self.failure[2])
        if operation == "put-object":
            self.assertNotIn(key, self.objects)
            self.objects[key] = Path(command[command.index("--body") + 1]).read_bytes()
        else:
            payload = self.objects[key]
            Path(command[-1]).write_bytes(payload if not key.endswith(self.corrupt or "\0") else payload + b"x")
        return subprocess.CompletedProcess(command, 0)

    def run_mock(self):
        with patch.object(automatic, "automation_lock", side_effect=lambda _: nullcontext()), \
             patch.object(automatic, "compose_backup", return_value=self.bundle) as create, \
             patch.object(automatic.time, "time", return_value=self.now), \
             patch.object(automatic.subprocess, "run", side_effect=self.cli):
            automatic.run_backup(self.output, self.state)
            create.assert_called_once_with(self.output, quiet=True)

    def test_order_success_and_retention(self):
        expired = backup.create_backup(self.output, DUMP)
        untracked = backup.create_backup(self.output, DUMP)
        recent = backup.create_backup(self.output, DUMP)
        incomplete = self.output / ".incomplete-fixture"
        incomplete.mkdir()
        automatic.save_state(self.state, {"last_success": self.now - 100, "verified": {
            expired.name: self.now - automatic.RETENTION,
            recent.name: self.now - automatic.RETENTION + 1,
        }})
        self.run_mock()
        payload = f"{self.bundle.name}.sql.gz"
        self.assertEqual(self.calls, [("put-object", payload), ("put-object", backup.CHECKSUM),
                                     ("get-object", payload), ("get-object", backup.CHECKSUM)])
        self.assertFalse(expired.exists())
        self.assertTrue(all(path.exists() for path in (untracked, recent, incomplete, self.bundle)))
        self.assertEqual(automatic.read_state(self.state)["last_success"], self.now)

    def test_s3_failures_keep_local_bundle_and_last_success(self):
        payload = f"{self.bundle.name}.sql.gz"
        original = {"last_success": self.now - 500, "verified": {}}
        automatic.save_state(self.state, original)
        for failure, corrupt in (
            (("put-object", payload, 254), None),
            (("put-object", backup.CHECKSUM, 1), None),
            (("get-object", payload, 1), None),
            (("get-object", backup.CHECKSUM, 1), None),
            (None, backup.CHECKSUM),
            (None, payload),
        ):
            with self.subTest(failure=failure, corrupt=corrupt):
                self.failure, self.corrupt = failure, corrupt
                self.calls.clear()
                self.objects.clear()
                with self.assertRaises((RuntimeError, ValueError)):
                    self.run_mock()
                if failure and failure[:2] == ("put-object", payload):
                    self.assertEqual(self.calls, [("put-object", payload)])
                self.assertEqual(automatic.read_state(self.state), original)
                self.assertTrue(self.bundle.is_dir())
                self.assertFalse(list(self.state.glob("download-*")))

    def test_backup_lock_retries_only_on_contention(self):
        busy = backup.DeploymentLockBusy("fixture lock")
        with patch.object(automatic, "compose_backup", side_effect=[busy, self.bundle]), \
             patch.object(automatic.time, "sleep") as sleep:
            self.assertEqual(automatic.create_with_retry(self.output), self.bundle)
            sleep.assert_called_once_with(30)
        with patch.object(automatic, "compose_backup", side_effect=busy) as create, \
             patch.object(automatic.time, "sleep") as sleep:
            with self.assertRaises(backup.DeploymentLockBusy):
                automatic.create_with_retry(self.output)
            self.assertEqual(create.call_count, 4)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [30, 60, 120])
        with patch.object(automatic, "compose_backup", side_effect=RuntimeError("fixture dump error")) as create:
            with self.assertRaisesRegex(RuntimeError, "fixture dump error"):
                automatic.create_with_retry(self.output)
            self.assertEqual(create.call_count, 1)

    def test_stale_at_six_hours(self):
        with patch.object(automatic.time, "time", return_value=self.now):
            self.assertEqual(automatic.status(self.state), 1)
            for age, code in [(automatic.MAX_AGE - 1, 0), (automatic.MAX_AGE, 1)]:
                automatic.save_state(self.state, {"last_success": self.now - age, "verified": {}})
                self.assertEqual(automatic.status(self.state), code)

    @unittest.skipUnless(os.name == "posix", "requires Linux flock")
    def test_stale_while_running_and_symlink_refusal(self):
        with automatic.automation_lock(self.state), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(automatic.status(self.state), 1)
            self.assertIn("running", output.getvalue())
        link = self.output.parent / "linked-backups"
        link.symlink_to(self.output, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            automatic.run_backup(link, self.state)
        self.assertTrue(self.bundle.is_dir())

    def test_unexpected_content_preserved(self):
        old = backup.create_backup(self.output, DUMP)
        extra = old / "manual"
        extra.write_text("keep")
        automatic.save_state(self.state, {"last_success": 1, "verified": {old.name: 1}})
        with self.assertRaisesRegex(RuntimeError, "Unexpected content"):
            self.run_mock()
        self.assertTrue(extra.exists())

    @unittest.skipUnless(os.name == "posix", "requires Linux flock")
    def test_duplicate_run_refused_before_backup(self):
        with automatic.automation_lock(self.state), patch.object(automatic, "compose_backup") as create:
            with self.assertRaisesRegex(RuntimeError, "Another automatic backup is running"):
                automatic.run_backup(self.output, self.state)
            create.assert_not_called()
        with automatic.automation_lock(self.state):
            pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
