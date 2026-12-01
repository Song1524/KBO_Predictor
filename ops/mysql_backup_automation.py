"""Verify off-host MySQL backups and report the age of the last verified copy."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import subprocess
import stat
import sys
import tempfile
import time

from mysql_backup import CHECKSUM, DeploymentLockBusy, compose_backup, sha256, sync_directory, verified_backup


BUCKET = "playball-mysql-backups"
PREFIX = "mysql/"
BACKUPS = Path("backend/db/backups")
STATE = Path("/var/lib/playball-mysql-backup")
MAX_AGE = 6 * 60 * 60
RETENTION = 2 * 24 * 60 * 60
RETRY_DELAYS = (30, 60, 120)
BUNDLE = re.compile(r"kbo-mysql-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")


@contextmanager
def automation_lock(state):
    if os.name != "posix":
        raise RuntimeError("The automatic backup lock requires Linux.")
    import fcntl

    with (state / "automation.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise RuntimeError("Another automatic backup is running.") from None
        yield


def create_with_retry(output):
    for delay in (*RETRY_DELAYS, None):
        try:
            return compose_backup(output, quiet=True)
        except DeploymentLockBusy:
            if delay is None:
                raise
            print(f"Deployment lock busy; retrying backup in {delay}s.", flush=True)
            time.sleep(delay)


def s3(operation, key, path):
    command = ["aws", "--no-cli-pager", "--no-cli-auto-prompt", "s3api", operation,
               "--bucket", BUCKET, "--key", key]
    if operation == "put-object":
        command += ["--body", str(path), "--if-none-match", "*"]
    else:
        command.append(str(path))
    result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=180)
    if result.returncode:
        raise RuntimeError(f"S3 {operation} failed for {path.name} (AWS CLI exit {result.returncode}).")


def verify_offsite(bundle, state):
    if not BUNDLE.fullmatch(bundle.name):
        raise ValueError("Invalid backup bundle name.")
    with verified_backup(bundle) as original:
        payload = Path(original.name)
        original_digest = sha256(original)
        manifest = bundle / CHECKSUM
        original_manifest = manifest.read_bytes()
        key = f"{PREFIX}{bundle.name}/"
        s3("put-object", key + payload.name, payload)
        s3("put-object", key + CHECKSUM, manifest)
        with tempfile.TemporaryDirectory(prefix="download-", dir=state) as temporary:
            download = Path(temporary)
            s3("get-object", key + payload.name, download / payload.name)
            s3("get-object", key + CHECKSUM, download / CHECKSUM)
            if (download / CHECKSUM).read_bytes() != original_manifest:
                raise ValueError("Downloaded SHA256SUMS differs from the local manifest.")
            with verified_backup(download) as restored:
                if sha256(restored) != original_digest:
                    raise ValueError("Downloaded backup differs from the original.")


def read_state(directory):
    try:
        return json.loads((directory / "verified.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"last_success": None, "verified": {}}


def save_state(directory, state):
    fd, name = tempfile.mkstemp(prefix=".verified-", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(directory / "verified.json")
        sync_directory(directory)
    finally:
        temporary.unlink(missing_ok=True)


def prune_bundle(path):
    expected = {CHECKSUM, path.name + ".sql.gz"}
    if os.name == "posix":
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        absolute = path.absolute()
        parent = os.open(absolute.anchor, flags)
        try:
            for part in absolute.parent.parts[1:]:
                child = os.open(part, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            bundle = os.open(path.name, flags, dir_fd=parent)
            try:
                entries = os.listdir(bundle)
                if any(name not in expected or not stat.S_ISREG(
                    os.stat(name, dir_fd=bundle, follow_symlinks=False).st_mode
                ) for name in entries):
                    raise RuntimeError("Unexpected content in verified backup; cleanup stopped.")
                for name in entries:
                    os.unlink(name, dir_fd=bundle)
                os.rmdir(path.name, dir_fd=parent)
            finally:
                os.close(bundle)
        finally:
            os.close(parent)
    else:
        entries = list(path.iterdir())
        if any(p.name not in expected or p.is_symlink() or not p.is_file() for p in entries):
            raise RuntimeError("Unexpected content in verified backup; cleanup stopped.")
        for entry in entries:
            entry.unlink()
        path.rmdir()


def run_backup(output, directory):
    with automation_lock(directory):
        if any(p.is_symlink() for p in (output, *output.absolute().parents)):
            raise RuntimeError("Refusing a symlink in the backup directory path.")
        state = read_state(directory)
        bundle = create_with_retry(output)
        print(f"Local backup created: {bundle.name}", flush=True)
        verify_offsite(bundle, directory)
        now = int(time.time())
        state["last_success"] = now
        state["verified"][bundle.name] = now
        save_state(directory, state)
        print(f"Off-host backup verified: {bundle.name}", flush=True)
        pruned = False
        for name, verified_at in list(state["verified"].items()):
            if not BUNDLE.fullmatch(name) or now - verified_at < RETENTION:
                continue
            path = output / name
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise RuntimeError("Refusing to prune an unexpected local backup path.")
            if path.exists():
                prune_bundle(path)
                print(f"Pruned verified local backup: {name}", flush=True)
            del state["verified"][name]
            pruned = True
        if pruned:
            save_state(directory, state)


def status(directory):
    activity = "idle"
    if sys.platform.startswith("linux"):
        try:
            info = (directory / "automation.lock").stat()
        except FileNotFoundError:
            pass
        else:
            # Observe without taking a lock that could make an arriving timer skip its run.
            key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
            with open("/proc/locks", encoding="ascii") as locks:
                if any(line.split()[1:4] == ["FLOCK", "ADVISORY", "WRITE"] and
                       line.split()[5] == key for line in locks):
                    activity = "running"
    last = read_state(directory)["last_success"]
    if last is None:
        print(f"STALE: no verified off-host backup recorded. Automation: {activity}.")
        return 1
    age = int(time.time()) - last
    stamp = datetime.fromtimestamp(last, timezone.utc).isoformat()
    fresh = 0 <= age < MAX_AGE
    print(f"{'OK' if fresh else 'STALE'}: last verified backup {stamp}, age {age}s. Automation: {activity}.")
    return 0 if fresh else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "status"))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command == "status":
            return status(STATE)
        run_backup(BACKUPS, STATE)
        return 0
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError, EOFError) as error:
        # Only our own explicit messages may be emitted; OS and CLI exceptions can contain input.
        detail = str(error) if type(error) in (RuntimeError, DeploymentLockBusy) else type(error).__name__
        print(f"Automatic backup failed: {detail}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
