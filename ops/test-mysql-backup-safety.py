"""Check backup publication failures and Linux interoperability with deploy's flock."""

import errno
import gzip
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import mysql_backup as backup


DUMP = [sys.executable, "-c", "print('-- Dump completed on synthetic')"]


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.output = Path(self.temporary.name) / "backups"

    def test_file_sync_failures(self):
        for fail_on in (1, 2):
            with self.subTest(file=fail_on), patch.object(backup, "sync_directory"):
                with patch.object(backup.os, "fsync",
                                  side_effect=[None] * (fail_on - 1) + [OSError(errno.EIO, "file sync")]):
                    with self.assertRaisesRegex(OSError, "file sync"):
                        backup.create_backup(self.output, DUMP)
                self.assertEqual(list(self.output.iterdir()), [])

    def test_directory_sync_failures(self):
        for fail_on in (1, 2, 3):
            with self.subTest(directory=fail_on), patch.object(
                backup, "sync_directory",
                side_effect=[None] * (fail_on - 1) + [OSError(errno.EIO, "directory sync")],
            ):
                with self.assertRaisesRegex(OSError, "directory sync"):
                    backup.create_backup(self.output, DUMP)
                self.assertEqual(list(self.output.iterdir()), [])

    def test_private_publication_and_incomplete_rejection(self):
        completed = backup.create_backup(self.output, DUMP)
        with backup.verified_backup(completed):
            pass
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(completed.stat().st_mode), 0o700)
            self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in completed.iterdir()))
        staged = completed.rename(self.output / ".incomplete-fixture")
        with self.assertRaisesRegex(ValueError, "unpublished"):
            with backup.verified_backup(staged):
                self.fail("Opened unpublished backup")


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("flock"), "requires Linux flock")
class DeploymentLockTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        original = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, original)
        subprocess.run(["git", "init", "-q"], check=True)
        self.lock = self.repo / ".git" / "playball-deploy.lock"
        self.output = self.repo / "backups"

    def external_lock(self):
        return subprocess.run(["flock", "-n", str(self.lock), "true"]).returncode

    def test_existing_deploy_lock_prevents_backup_before_any_docker_command(self):
        command = ["flock", "-n", str(self.lock), "sh", "-c", "echo ready; cat >/dev/null"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as locker:
            try:
                self.assertEqual(locker.stdout.readline().strip(), "ready")
                with self.assertRaisesRegex(RuntimeError, "backup was not started"):
                    backup.compose_backup(self.output)
                self.assertFalse(self.output.exists())
            finally:
                locker.stdin.close()
        self.assertEqual(self.external_lock(), 0)

    def test_backup_holds_lock_during_preflight_and_publication(self):
        real_output = subprocess.check_output

        def check_output(command, **kwargs):
            if command[0] == "git":
                return real_output(command, **kwargs)
            self.assertEqual(self.external_lock(), 1)
            return "1 1 0 0 0 0"

        def create(*args, **kwargs):
            self.assertEqual(self.external_lock(), 1)
            with self.assertRaisesRegex(RuntimeError, "backup was not started"):
                backup.compose_backup(self.output)
            raise OSError(errno.EIO, "failed backup")

        with patch.object(backup.subprocess, "check_output", side_effect=check_output), \
             patch.object(backup, "create_backup", side_effect=create):
            with self.assertRaisesRegex(OSError, "failed backup"):
                backup.compose_backup(self.output)
        self.assertEqual(self.external_lock(), 0)
        self.assertTrue(self.lock.is_file())

    def test_killed_owner_releases_lock(self):
        command = [
            sys.executable, "-B", "-c",
            "import sys, time; sys.path.insert(0, sys.argv[1]); import mysql_backup\n"
            "with mysql_backup.deployment_lock():\n print('ready', flush=True); time.sleep(60)",
            str(Path(backup.__file__).resolve().parent),
        ]
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as owner:
            try:
                self.assertEqual(owner.stdout.readline().strip(), "ready")
                self.assertEqual(self.external_lock(), 1)
            finally:
                owner.kill()
        self.assertEqual(self.external_lock(), 0)

    @unittest.skipUnless(os.environ.get("KBO_TEST_BACKUP_COMPOSE") == "1", "Docker smoke test is opt-in")
    def test_real_compose_backup(self):
        project = f"kbo-backup-test-{uuid4().hex}"
        (self.repo / "fixture.sql").write_text(
            "CREATE TABLE probe (id INT PRIMARY KEY, label VARCHAR(32)) ENGINE=InnoDB;\n"
            "INSERT INTO probe VALUES (1, 'synthetic-backup-probe');\n", encoding="ascii",
        )
        (self.repo / "compose.yaml").write_text(f"""name: {project}
services:
  db:
    image: mysql:8.4
    environment:
      MYSQL_DATABASE: 'fixture'
      MYSQL_USER: 'fixture'
      MYSQL_PASSWORD: 'synthetic-only'
      MYSQL_ROOT_PASSWORD: 'synthetic-root-only'
    volumes:
      - data:/var/lib/mysql
      - ./fixture.sql:/docker-entrypoint-initdb.d/fixture.sql:ro
    healthcheck:
      test: ['CMD', 'mysqladmin', 'ping', '--protocol=TCP', '--host=127.0.0.1', '--silent']
      interval: 2s
      retries: 60
volumes:
  data:
""", encoding="ascii")
        # Ignore inherited Compose overrides so setup and cleanup target only this random project.
        environment = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSE_")}
        environment["COMPOSE_PROJECT_NAME"] = project
        with patch.dict(os.environ, environment, clear=True):
            try:
                subprocess.run(["docker", "compose", "up", "-d", "--wait", "--wait-timeout", "120"],
                               check=True, timeout=300)
                completed = backup.compose_backup(self.output)
                with backup.verified_backup(completed) as stream, gzip.GzipFile(fileobj=stream) as dump:
                    self.assertIn(b"synthetic-backup-probe", dump.read())
                if mysql_bin := os.environ.get("KBO_TEST_MYSQL_BIN"):
                    with backup.restore_isolated(completed, Path(mysql_bin)) as restored:
                        self.assertEqual(restored.sql("SELECT id, label FROM probe", backup.RESTORE_SCHEMA),
                                         "1\tsynthetic-backup-probe")
            finally:
                subprocess.run(["docker", "compose", "down", "--volumes"], check=True, timeout=90)


if __name__ == "__main__":
    unittest.main(verbosity=2)
