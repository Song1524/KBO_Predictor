"""Integration check against fresh, synthetic MySQL servers only (no database URL accepted)."""
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import tempfile

from mysql_backup import (DUMP_OPTIONS, RESTORE_SCHEMA, create_backup, free_port,
                          isolated_mysql, prepare_audit, restore_isolated)

fixture = runpy.run_path(str(Path(__file__).with_name("test-mysql-backup.py")))
LINE = r"(users|games) targets=(\d+) checked=(\d+) NORMAL=(\d+) INCONSISTENT=(\d+) UNVERIFIED=(\d+) INCOMPLETE=(\d+)"


def check(jar, root, code, java_args=()):
    process = subprocess.run(["java", *java_args, "-jar", str(jar), str(root)], capture_output=True,
                             text=True, timeout=90)
    assert process.returncode == code and not process.stderr, "Unexpected exit or diagnostic output"
    user, game, summary = process.stdout.splitlines()
    assert re.fullmatch(rf"execution_errors={int(code == 2)} elapsed_ms=\d+", summary)
    rows = []
    for name, line in (("users", user), ("games", game)):
        match = re.fullmatch(LINE, line)
        assert match and match[1] == name, "Non-aggregate output"
        rows.append(tuple(map(int, match.groups()[1:])))
    return rows


def check_runtime(jar, server, work):
    settings = work / "audit.jfc"
    recording = work / "audit.jfr"
    settings.write_text("""<configuration version="2.0" label="audit">
<event name="jdk.SocketRead"><setting name="enabled">true</setting><setting name="threshold">0 ms</setting></event>
<event name="jdk.SocketWrite"><setting name="enabled">true</setting><setting name="threshold">0 ms</setting></event>
<event name="jdk.ThreadStart"><setting name="enabled">true</setting></event>
</configuration>""", encoding="ascii")
    check(jar, server.directory, 0, ["-Xlog:jfr+startup=off",
          f"-XX:StartFlightRecording=settings={settings},filename={recording}"])
    output = subprocess.check_output(["jfr", "print", "--json", str(recording)])
    sockets = 0
    for event in json.loads(output)["recording"]["events"]:
        values = event["values"]
        if event["type"] in ("jdk.SocketRead", "jdk.SocketWrite"):
            assert values["address"] == "127.0.0.1" and values["port"] == server.port
            sockets += 1
        elif event["type"] == "jdk.ThreadStart":
            assert not values["thread"]["javaName"].startswith(("kbo-scheduler-", "http-nio-", "Tomcat"))
    assert sockets, "No JDBC traffic observed"


def check_private_restore(args, backup):
    command = [sys.executable, "-B", "-u", str(Path(__file__).with_name("mysql_backup.py")),
               "restore", str(backup), "--mysql-bin", str(args.mysql_bin), "--prepare-audit"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        try:
            prefix = "Restore audit directory: "
            line = process.stdout.readline().strip()
            assert line.startswith(prefix), "Missing restore directory"
            root = Path(line[len(prefix):])
            assert process.stdout.readline().startswith("Restored only to 127.0.0.1:")
            assert process.stdout.readline().startswith("Temporary app password file:")
            assert stat.S_IMODE(root.stat().st_mode) == 0o700
            for name in ("audit-port", "audit-password", "app-password"):
                info = (root / name).lstat()
                assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                assert info.st_uid == os.getuid()
        finally:
            process.communicate(input="\n", timeout=60)
    assert process.returncode == 0 and not root.exists()
    print("PASS private restore directory, owner-only credentials and cleanup")


def test(args, work):
    with isolated_mysql(args.mysql_bin) as source:
        schema = fixture["SOURCE_SCHEMA"]
        source.create_schema(schema)
        with fixture["application"](source, schema, args.jar) as (port, _, _):
            admin, player, _ = fixture["populate"](source, port)
        source.sql("DELETE FROM point_histories WHERE user_id IN (SELECT id FROM users WHERE email='test@test.com')", schema)
        source.sql("DELETE FROM users WHERE email='test@test.com'", schema)
        backup = create_backup(work, source.client("mysqldump", user="kbo_drill") +
                               [*DUMP_OPTIONS, schema], source.credentials("kbo_drill"))
    if sys.platform.startswith("linux"):
        check_private_restore(args, backup)
    with restore_isolated(backup, args.mysql_bin) as server:
        prepare_audit(server)
        root = server.directory
        def sql(query):
            return server.sql(query, RESTORE_SCHEMA)
        def audit(code):
            before = fixture["snapshot"](server, RESTORE_SCHEMA)
            rows = check(args.audit_jar, root, code)
            assert fixture["snapshot"](server, RESTORE_SCHEMA) == before
            return rows

        users, games = audit(0)
        check_runtime(args.audit_jar, server, work)
        assert users[:3] == (3, 3, 3) and games[:3] == (1, 1, 1)
        password = (root / "audit-password").read_text()
        for statement in ("UPDATE users SET point=point", "CREATE TABLE denied (id INT)"):
            result = subprocess.run(server.client(user="kbo_audit") + [RESTORE_SCHEMA], input=statement,
                                    capture_output=True, text=True,
                                    env={**server.credentials(), "MYSQL_PWD": password})
            assert result.returncode and "1142" in result.stderr
        server.sql(r"GRANT UPDATE ON `kbo\_restore`.* TO 'kbo_audit'@'localhost'")
        audit(2)
        server.sql(r"REVOKE UPDATE ON `kbo\_restore`.* FROM 'kbo_audit'@'localhost'")
        sql(f"UPDATE users SET point=point+1 WHERE id={player}")
        users, games = audit(1)
        assert users[3] == 1 and games[3] == 0
        sql(f"UPDATE users SET point=point-1 WHERE id={player}")
        sql("UPDATE point_histories SET settlement_revision=7 WHERE type='PREDICTION_REWARD' AND settlement_revision=2")
        users, games = audit(1)
        assert users[3] == games[3] == 1
        sql(f"DELETE FROM point_histories WHERE user_id={admin}")
        assert audit(1)[0][4] == 1
        values = ",".join(f"({admin},1,1,'SIGNUP_BONUS','synthetic')" for _ in range(1001))
        sql("INSERT INTO point_histories(user_id,point_change,balance_after,type,description) VALUES " + values)
        assert audit(1)[0][5] == 1
        # Exercise a second ID page without disclosing the identifiers.
        values = ",".join(f"('p{i}@example.test','p{i}','LOCAL',0,'USER','ACTIVE',NOW(),NOW())"
                          for i in range(101))
        sql("INSERT INTO users(email,nickname,provider,point,role,status,created_at,updated_at) VALUES " + values)
        assert audit(1)[0][:2] == (104, 104)
        # Wrong data directory even with valid connection information.
        with tempfile.TemporaryDirectory(prefix="kbo-mysql-isolated-") as fake:
            fake = Path(fake)
            (fake / "data").mkdir()
            for file in ("audit-port", "audit-password", "data/auto.cnf"):
                (fake / file).write_bytes((root / file).read_bytes())
            check(args.audit_jar, fake, 2)
        sql("UPDATE flyway_schema_history SET version='28' WHERE version='27'")
        audit(2)
        sql("UPDATE flyway_schema_history SET version='27' WHERE version='28'")
        (root / "audit-port").write_text(str(free_port()))
        audit(2)
        (root / "audit-port").write_text("3307")
        audit(2)
    # Preserve the full schema but use no users and no games.
    with isolated_mysql(args.mysql_bin) as empty:
        empty.create_schema(RESTORE_SCHEMA)
        with fixture["application"](empty, RESTORE_SCHEMA, args.jar):
            pass
        empty.sql("DELETE FROM point_histories", RESTORE_SCHEMA)
        empty.sql("DELETE FROM users", RESTORE_SCHEMA)
        prepare_audit(empty)
        assert all(row == (0, 0, 0, 0, 0, 0) for row in check(args.audit_jar, empty.directory, 1))
    print("PASS synthetic restore audit: scopes, statuses, paging, privileges, identity, failures, aggregate output, unchanged data")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--mysql-bin", "--jar", "--audit-jar"):
        parser.add_argument(option, required=True, type=Path)
    with tempfile.TemporaryDirectory() as temporary:
        test(parser.parse_args(), Path(temporary))
