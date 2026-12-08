"""Create a Compose MySQL backup or restore it into a newly launched local server."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import gzip
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time


CHECKSUM = "SHA256SUMS"
RESTORE_SCHEMA = "kbo_restore"


class DeploymentLockBusy(RuntimeError):
    """Another deployment or backup holds the shared lock."""


DUMP_OPTIONS = [
    "--single-transaction", "--quick", "--skip-lock-tables", "--skip-add-locks",
    "--skip-add-drop-table", "--no-tablespaces", "--set-gtid-purged=OFF",
    "--hex-blob", "--default-character-set=utf8mb4", "--comments", "--dump-date",
]
SHAPE_QUERY = """
SELECT IF(LEFT(VERSION(), 4) = '8.4.', 1, 0),
  (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()),
  (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()
     AND (table_type <> 'BASE TABLE' OR NOT (engine <=> 'InnoDB'))),
  (SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema = DATABASE()),
  (SELECT COUNT(*) FROM information_schema.routines WHERE routine_schema = DATABASE()),
  (SELECT COUNT(*) FROM information_schema.events WHERE event_schema = DATABASE())
"""


def require_schema_shape(output):
    values = output.split()
    if len(values) != 6 or values[0] != "1" or int(values[1]) < 1 or values[2:] != ["0"] * 4:
        raise RuntimeError("Expected a nonempty MySQL 8.4 schema containing only InnoDB base tables.")


@contextmanager
def deployment_lock():
    if os.name != "posix":
        raise RuntimeError("Compose backup requires Linux/Ubuntu flock; verify and the isolated restore drill support Windows.")
    import fcntl

    path = subprocess.check_output(
        ["git", "rev-parse", "--git-path", "playball-deploy.lock"], text=True,
    ).strip()
    with open(path, "ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            raise DeploymentLockBusy("Deployment or backup already holds playball-deploy.lock; backup was not started.") from None
        yield lock.fileno()


def compose_backup(output, *, quiet=False):
    # The password is already in the database container's environment.
    # Pass it through the client environment, never through command arguments.
    shell = (
        'set -eu; export MYSQL_PWD="$MYSQL_PASSWORD"; client="$1"; shift; '
        'export MYSQL_TEST_LOGIN_FILE=/dev/null; '
        'exec "$client" --no-defaults --protocol=TCP --host=127.0.0.1 --port=3306 '
        '--user="$MYSQL_USER" "$@" "$MYSQL_DATABASE"'
    )
    prefix = ["docker", "compose", "exec", "-T", "db", "sh", "-c", shell, "--"]
    with deployment_lock() as lock_fd:
        stderr = subprocess.DEVNULL if quiet else None
        # Keep the lock if the Python process is killed while a Docker client is still running.
        check = subprocess.check_output(
            prefix + ["mysql", "--batch", "--skip-column-names", "--execute", SHAPE_QUERY],
            stdin=subprocess.DEVNULL, stderr=stderr, text=True, pass_fds=(lock_fd,),
        )
        require_schema_shape(check)
        return create_backup(output, prefix + ["mysqldump", *DUMP_OPTIONS], stderr=stderr, pass_fds=(lock_fd,))


def sha256(stream):
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def sync_directory(path):
    if os.name == "nt":
        return  # Native Windows drill only. Compose backup requires POSIX.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def private_file(path):
    def opener(name, flags):
        return os.open(name, flags, 0o600)
    return open(path, "xb", opener=opener)


def create_backup(output, command, env=None, *, stderr=None, pass_fds=()):
    output.mkdir(mode=0o700, exist_ok=True)
    # Persist the output directory entry as well, including on the first backup.
    sync_directory(output.parent)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = output / f"kbo-mysql-{stamp}-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory(prefix=".incomplete-", dir=output) as temporary:
        stage = Path(temporary)
        archive = stage / f"{destination.name}.sql.gz"
        stage.chmod(0o700)
        with private_file(archive) as compressed:
            with gzip.GzipFile(fileobj=compressed, mode="wb") as zipped:
                with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=stderr, pass_fds=pass_fds) as dump:
                    try:
                        shutil.copyfileobj(dump.stdout, zipped)
                    except BaseException:
                        dump.kill()
                        raise
                    if dump.wait() != 0:
                        raise RuntimeError(f"mysqldump failed (exit {dump.returncode}); backup was not published.")
            compressed.flush()
            os.fsync(compressed.fileno())
        with archive.open("rb") as stream:
            digest = sha256(stream)
            stream.seek(0)
            check_dump_end(stream)
        with private_file(stage / CHECKSUM) as manifest:
            manifest.write(f"{digest}  {archive.name}\n".encode("ascii"))
            manifest.flush()
            os.fsync(manifest.fileno())
        sync_directory(stage)
        stage.rename(destination)
        try:
            sync_directory(output)
        except OSError:
            destination.rename(stage)
            raise
    return destination


def check_dump_end(stream):
    tail = b""
    with gzip.GzipFile(fileobj=stream) as zipped:
        while chunk := zipped.read(1024 * 1024):
            tail = (tail + chunk)[-512:]
    if not tail.rstrip().split(b"\n")[-1].startswith(b"-- Dump completed on "):
        raise ValueError("Missing mysqldump completion footer.")


@contextmanager
def verified_backup(directory):
    if directory.resolve().name.startswith(".incomplete-"):
        raise ValueError("Refusing an unpublished backup directory.")
    manifest = (directory / CHECKSUM).read_text(encoding="ascii")
    match = re.fullmatch(r"([0-9a-f]{64})  (kbo-mysql-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.sql\.gz)\n", manifest)
    if not match:
        raise ValueError("Invalid checksum manifest.")
    with (directory / match[2]).open("rb") as stream:
        if sha256(stream) != match[1]:
            raise ValueError("Backup SHA-256 does not match.")
        stream.seek(0)
        check_dump_end(stream)
        stream.seek(0)
        yield stream


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class IsolatedMySql:
    def __init__(self, bin_dir, directory):
        self.bin_dir = bin_dir.resolve(strict=True)
        self.directory = directory.resolve(strict=True)
        self.data = self.directory / "data"
        self.port = free_port()
        self.root_password = secrets.token_hex(24)
        self.app_password = secrets.token_hex(24)

    def binary(self, name):
        return str(self.bin_dir / (name + (".exe" if os.name == "nt" else "")))

    def client(self, name="mysql", user="root"):
        return [self.binary(name), "--no-defaults", "--protocol=TCP",
                "--host=127.0.0.1", f"--port={self.port}", f"--user={user}",
                "--default-character-set=utf8mb4"]

    def credentials(self, user="root"):
        return {**os.environ, "MYSQL_PWD": self.root_password if user == "root" else self.app_password,
                "MYSQL_TEST_LOGIN_FILE": str(self.directory / "absent.mylogin.cnf")}

    def sql(self, statement, schema=None, user="root"):
        command = self.client(user=user) + ["--batch", "--skip-column-names"]
        if schema:
            command += ["--database", schema]
        return subprocess.check_output(
            command, input=statement.encode("utf-8"), stderr=subprocess.PIPE,
            env=self.credentials(user), timeout=15,
        ).decode("utf-8").replace("\r\n", "\n").strip()

    def verify_identity(self):
        version, port, data = self.sql("SELECT VERSION(), @@port, @@datadir").split("\t")
        if not version.startswith("8.4.") or int(port) != self.port or Path(data).resolve() != self.data:
            raise RuntimeError("Refusing to use a server other than the isolated MySQL 8.4 instance.")

    def create_schema(self, schema):
        if not re.fullmatch(r"kbo_(source|restore)", schema):
            raise ValueError("Invalid drill schema.")
        self.verify_identity()
        self.sql(f"CREATE DATABASE {schema} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;")
        self.sql(
            f"CREATE USER IF NOT EXISTS 'kbo_drill'@'localhost' IDENTIFIED BY '{self.app_password}';"
            f"GRANT ALL ON {schema}.* TO 'kbo_drill'@'localhost';"
        )


@contextmanager
def isolated_mysql(bin_dir):
    with tempfile.TemporaryDirectory(prefix="kbo-mysql-isolated-") as temporary:
        server = IsolatedMySql(bin_dir, Path(temporary))
        process_args = [server.binary("mysqld"), "--no-defaults",
                        f"--basedir={server.bin_dir.parent.as_posix()}", f"--datadir={server.data.as_posix()}"]
        with (server.directory / "mysql.log").open("wb") as log:
            subprocess.run(process_args + ["--initialize-insecure"],
                           stdin=subprocess.DEVNULL, stdout=log, stderr=log, check=True, timeout=90)
            init = server.directory / "initialize.sql"
            with os.fdopen(os.open(init, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as script:
                script.write(f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{server.root_password}';\n")
            args = process_args + ["--bind-address=127.0.0.1", f"--port={server.port}",
                                   "--mysqlx=OFF", "--default-time-zone=+09:00",
                                   "--skip-log-bin", f"--init-file={init.as_posix()}",
                                   f"--pid-file={(server.directory / 'mysql.pid').as_posix()}"]
            if os.name == "nt":
                args.append("--console")
            else:
                args.append(f"--socket={(server.directory / 'mysql.sock').as_posix()}")
            with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=log) as process:
                ready = False
                try:
                    deadline = time.monotonic() + 60
                    last_error = ""
                    while True:
                        if process.poll() is not None or time.monotonic() >= deadline:
                            raise RuntimeError(f"Isolated MySQL failed to start. {last_error}")
                        try:
                            server.verify_identity()
                            ready = True
                            break
                        except subprocess.CalledProcessError as error:
                            match = re.search(rb"ERROR [0-9]+", error.stderr)
                            last_error = match[0].decode("ascii") if match else ""
                            time.sleep(0.25)
                    init.unlink()
                    yield server
                finally:
                    if process.poll() is None:
                        if ready:
                            try:
                                server.verify_identity()
                                subprocess.run(server.client("mysqladmin") + ["shutdown"],
                                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, env=server.credentials(), timeout=15,
                                               check=True)
                            except (RuntimeError, subprocess.SubprocessError):
                                process.terminate()
                        else:
                            process.terminate()
                        try:
                            process.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()


@contextmanager
def restore_isolated(directory, bin_dir):
    with verified_backup(directory) as stream, isolated_mysql(bin_dir) as server:
        server.create_schema(RESTORE_SCHEMA)
        command = server.client(user="kbo_drill") + [
            "--binary-mode", "--local-infile=0",
            "--database", RESTORE_SCHEMA,
        ]
        with gzip.GzipFile(fileobj=stream) as zipped, subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=server.credentials("kbo_drill"),
        ) as restore:
            try:
                shutil.copyfileobj(zipped, restore.stdin)
                restore.stdin.close()
            except BrokenPipeError:
                raise RuntimeError("MySQL rejected the dump; isolated restoration failed.") from None
            if restore.wait() != 0:
                raise RuntimeError(f"MySQL restore failed (exit {restore.returncode}).")
        yield server


def prepare_audit(server):
    """Provision a reader only on the newly launched restore server."""
    server.verify_identity()
    password = secrets.token_hex(24)
    server.sql("CREATE USER 'kbo_audit'@'localhost' IDENTIFIED BY '" + password + "'")
    # Database grants treat underscore as a wildcard with partial_revokes OFF.
    server.sql(r"GRANT SELECT ON `kbo\_restore`.* TO 'kbo_audit'@'localhost'")
    for name, value in (("audit-port", str(server.port)), ("audit-password", password)):
        with os.fdopen(os.open(server.directory / name,
                               os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
            handle.write(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup")
    backup.add_argument("--output", type=Path, default=Path("backend/db/backups"))
    verify = commands.add_parser("verify")
    verify.add_argument("directory", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("directory", type=Path)
    restore.add_argument("--mysql-bin", type=Path, required=True)
    restore.add_argument("--prepare-audit", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "backup":
            print(compose_backup(args.output))
        elif args.command == "verify":
            with verified_backup(args.directory):
                print("Backup checksum, gzip stream and completion footer verified.")
        else:
            with restore_isolated(args.directory, args.mysql_bin) as server:
                if args.prepare_audit:
                    prepare_audit(server)
                    print(f"Restore audit directory: {server.directory}")
                credential = server.directory / "app-password"
                with os.fdopen(os.open(credential, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
                    handle.write(server.app_password)
                print(f"Restored only to 127.0.0.1:{server.port}/{RESTORE_SCHEMA} as kbo_drill.")
                print(f"Temporary app password file: {credential}")
                input("Press Enter to shut down and discard the isolated server: ")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, EOFError) as error:
        # CalledProcessError may contain command arguments or SQL. Avoid dumping its contents.
        parser.exit(1, f"Backup/restore failed: {type(error).__name__}"
                    + (f": {error}\n" if not isinstance(error, subprocess.SubprocessError) else "\n"))


if __name__ == "__main__":
    main()
