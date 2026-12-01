"""Run a destructive-to-fixtures-only backup drill using local MySQL 8.4 and a backend JAR."""

import argparse
from contextlib import contextmanager
import hashlib
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

from mysql_backup import (
    CHECKSUM, DUMP_OPTIONS, RESTORE_SCHEMA, SHAPE_QUERY, create_backup, free_port,
    isolated_mysql, require_schema_shape, restore_isolated, verified_backup,
)


SOURCE_SCHEMA = "kbo_source"
GAME_ID = 40001
PASSWORD = "SyntheticOnly42!"
SCHEDULERS = (
    "app.odds.closing-scheduler.enabled", "app.prediction.history-finalization-scheduler.enabled",
    "app.kbo-data.settlement-recovery.enabled", "app.kbo-data.sync-scheduler.enabled",
    "app.kbo-data.pregame-scheduler.enabled",
)


class Client:
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}"
        self.cookies = CookieJar()
        self.http = build_opener(ProxyHandler({}), HTTPCookieProcessor(self.cookies))

    def request(self, path, method="GET", body=None, status=200):
        headers = {}
        if method != "GET":
            headers["X-XSRF-TOKEN"] = next(c.value for c in self.cookies if c.name == "XSRF-TOKEN")
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                          headers=headers, method=method)
        with self.http.open(request, timeout=10) as response:
            assert response.status == status
            return json.load(response) if status != 204 else None

    def signup(self, name):
        self.request("/api/auth/csrf", status=204)
        return self.request("/api/auth/signup", "POST", {
            "email": f"{name}@backup-drill.example.test", "nickname": name, "password": PASSWORD,
        }, 201)["id"]

    def login(self, name):
        self.request("/api/auth/csrf", status=204)
        return self.request("/api/auth/login", "POST", {
            "email": f"{name}@backup-drill.example.test", "password": PASSWORD,
        })


@contextmanager
def application(server, schema, jar):
    server.verify_identity()
    port = free_port()
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("SPRING_", "SERVER_", "DB_", "APP_"))}
    environment.update(
        DB_URL=f"jdbc:mysql://127.0.0.1:{server.port}/{schema}?connectionTimeZone=Asia/Seoul",
        DB_USERNAME="kbo_drill", DB_PASSWORD=server.app_password,
    )
    command = ["java", "-jar", str(jar), "--spring.profiles.active=local",
               "--server.address=127.0.0.1", f"--server.port={port}",
               "--logging.level.org.hibernate.SQL=INFO", "--logging.level.org.hibernate.orm.jdbc.bind=OFF",
               *(f"--{key}=false" for key in SCHEDULERS)]
    log_path = server.directory / "application.log"
    with log_path.open("wb") as log, subprocess.Popen(
        command, env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
    ) as process:
        try:
            start = time.monotonic()
            while True:
                if process.poll() is not None or time.monotonic() - start > 90:
                    raise RuntimeError("Backend did not start:\n" +
                                       log_path.read_text(encoding="utf-8", errors="replace")[-4000:])
                try:
                    if Client(port).request("/actuator/health")["status"] == "UP":
                        break
                except URLError:
                    time.sleep(0.5)
            yield port, time.monotonic() - start, log_path
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


def populate(server, port):
    admin, player, opponent = Client(port), Client(port), Client(port)
    admin_id = admin.signup("drill-admin")
    player_id = player.signup("drill-player")
    opponent_id = opponent.signup("drill-opponent")
    admin.request("/api/auth/logout", "POST", status=204)
    server.sql(f"UPDATE users SET role='ADMIN' WHERE id={admin_id}", SOURCE_SCHEMA)
    assert admin.login("drill-admin")["role"] == "ADMIN"
    server.sql(f"""
       INSERT INTO games (id, external_game_id, season, game_date, game_time, home_team_id,
          away_team_id, stadium, status, prediction_close_at, created_at, updated_at)
       SELECT {GAME_ID}, 'backup-drill-game', YEAR(CURRENT_DATE), CURRENT_DATE + INTERVAL 1 DAY,
          '18:30:00', home.id, away.id, '합성 경기장', 'SCHEDULED',
          TIMESTAMP(CURRENT_DATE + INTERVAL 1 DAY, '18:20:00'), NOW(), NOW()
       FROM teams home CROSS JOIN teams away WHERE home.kbo_team_code='OB' AND away.kbo_team_code='LG';
    """, SOURCE_SCHEMA)
    admin.request(f"/api/admin/predictions/generate?gameId={GAME_ID}", "POST")
    for client, outcome in [(player, "HOME_WIN"), (opponent, "AWAY_WIN")]:
        client.request("/api/user-predictions", "POST",
                       {"gameId": GAME_ID, "selectedOutcome": outcome, "pointAmount": 100}, 201)
    server.sql(f"""UPDATE games SET status='FINISHED', result='HOME_WIN', home_score=4, away_score=2,
                   winner_team_id=home_team_id WHERE id={GAME_ID}""", SOURCE_SCHEMA)
    base = f"/api/admin/games/{GAME_ID}"
    admin.request(base + "/settlement", "POST")
    admin.request(base + "/settlement/rollback", "POST",
                  {"settlementRevision": 1, "reason": "Synthetic rollback drill"})
    admin.request(base + "/result", "PUT", {"settlementRevision": 1, "status": "FINISHED",
                  "homeScore": 1, "awayScore": 3, "reason": "Synthetic correction"})
    admin.request(base + "/settlement?rollbackRevision=1", "POST")
    return admin_id, player_id, opponent_id


def reconcile(port, ids):
    admin = Client(port)
    admin.login("drill-admin")
    prefix = "/api/admin/reconciliation"
    results = [admin.request(f"{prefix}/users/{user_id}") for user_id in ids]
    results.append(admin.request(f"{prefix}/games/{GAME_ID}"))
    assert all(result["status"] == "NORMAL" for result in results), results
    return results


def snapshot(server, schema):
    tables = server.sql("SHOW TABLES", schema).splitlines()
    result = {}
    for table in tables:
        ddl = server.sql(f"SHOW CREATE TABLE `{table}`", schema)
        # MySQL can render this character set explicitly after replaying the same collation.
        ddl = re.sub(r" CHARACTER SET utf8mb4(?= COLLATE utf8mb4_)", "", ddl)
        result[table] = (ddl, sorted(server.sql(f"SELECT * FROM `{table}`", schema).splitlines()))
    return result


def reject(operation, exception, match=None):
    try:
        operation()
    except exception as error:
        if match:
            assert match in str(error), error
    else:
        raise AssertionError("Expected rejection.")


def bad_archives(work, backup, bin_dir):
    def verify(directory):
        with verified_backup(directory):
            pass

    reject(lambda: verify(work / "missing"), FileNotFoundError)
    corrupt = work / "corrupt"
    shutil.copytree(backup, corrupt)
    payload = corrupt / f"{backup.name}.sql.gz"
    original = payload.read_bytes()
    payload.unlink()
    reject(lambda: verify(corrupt), FileNotFoundError)
    payload.write_bytes(original)
    payload.write_bytes(payload.read_bytes()[:-8])
    reject(lambda: verify(corrupt), ValueError, "SHA-256")
    digest = hashlib.sha256(payload.read_bytes()).hexdigest()
    (corrupt / CHECKSUM).write_text(f"{digest}  {payload.name}\n", encoding="ascii")
    reject(lambda: verify(corrupt), EOFError)
    failed = work / "failed"
    bad_dump = [sys.executable, "-c", "print('-- Dump completed on synthetic'); raise SystemExit(7)"]
    reject(lambda: create_backup(failed, bad_dump), RuntimeError, "exit 7")
    assert not list(failed.iterdir())
    reject(lambda: create_backup(failed, [sys.executable, "-c", "print('incomplete SQL')"]),
           ValueError, "footer")
    assert not list(failed.iterdir())
    with subprocess.Popen([sys.executable, str(Path(__file__).with_name("mysql_backup.py")), "restore",
                           str(backup), "--mysql-bin", str(bin_dir), "--host", "production.example.invalid"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as invalid:
        _, error = invalid.communicate(timeout=10)
        assert invalid.returncode == 2 and b"unrecognized arguments: --host" in error
    def wrong_bin():
        with restore_isolated(backup, work / "missing-bin"):
            pass
    reject(wrong_bin, FileNotFoundError)
    print("PASS missing backup, checksum mismatch, recomputed-checksum gzip corruption, failed/incomplete dump, invalid restore binary and external target rejection")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysql-bin", required=True, type=Path)
    parser.add_argument("--jar", required=True, type=Path)
    args = parser.parse_args()
    jar = args.jar.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="kbo-backup-drill-") as temporary:
        work = Path(temporary)
        with isolated_mysql(args.mysql_bin) as source:
            source.create_schema(SOURCE_SCHEMA)
            with application(source, SOURCE_SCHEMA, jar) as (port, _, _):
                ids = populate(source, port)
                expected_reconciliation = reconcile(port, ids)
                before = snapshot(source, SOURCE_SCHEMA)
                assert source.sql("SELECT COUNT(*) FROM flyway_schema_history WHERE success=1", SOURCE_SCHEMA) == "27"
                assert source.sql("SELECT revision,state FROM game_settlements ORDER BY revision", SOURCE_SCHEMA) == "1\tROLLED_BACK\n2\tSETTLED"
                assert len(before["user_predictions"][1]) == 2 and len(before["system_predictions"][1]) == 1
                assert len(before["point_histories"][1]) >= 8 and len(before["game_odds"][1]) == 1
                require_schema_shape(source.sql(SHAPE_QUERY, SOURCE_SCHEMA, user="kbo_drill"))
                clock = time.monotonic()
                backup = create_backup(work, source.client("mysqldump", user="kbo_drill") +
                                       [*DUMP_OPTIONS, SOURCE_SCHEMA], source.credentials("kbo_drill"))
                print(f"Backup: {time.monotonic()-clock:.2f}s, {(backup / (backup.name + '.sql.gz')).stat().st_size} compressed bytes")
        bad_archives(work, backup, args.mysql_bin)
        clock = time.monotonic()
        with restore_isolated(backup, args.mysql_bin) as target:
            print(f"Restore (checksum + fresh MySQL + import): {time.monotonic()-clock:.2f}s")
            after = snapshot(target, RESTORE_SCHEMA)
            assert after.keys() == before.keys(), (sorted(before.keys() - after.keys()), sorted(after.keys() - before.keys()))
            for table, (ddl, rows) in before.items():
                target_ddl, target_rows = after[table]
                assert target_ddl == ddl, (table, ddl, target_ddl)
                assert target_rows == rows, (table, len(rows), len(target_rows))
            print("PASS all table counts, rows and SHOW CREATE TABLE definitions match:",
                  ", ".join(f"{table}={len(rows)}" for table, (_, rows) in before.items()))
            for statement, error_code in (
                ("UPDATE user_predictions SET user_id=999999 WHERE user_id IS NOT NULL", b"1452"),
                ("UPDATE user_predictions SET point_amount=1 WHERE point_amount>0", b"3819"),
            ):
                try:
                    target.sql(statement, RESTORE_SCHEMA)
                except subprocess.CalledProcessError as error:
                    assert error_code in error.stderr, error.stderr
                else:
                    raise AssertionError("Expected constraint violation.")
            reject(lambda: target.create_schema(RESTORE_SCHEMA), subprocess.CalledProcessError)
            with application(target, RESTORE_SCHEMA, jar) as (port, startup, log):
                print(f"Restored backend startup to health UP: {startup:.2f}s")
                assert "No migration necessary" in log.read_text(encoding="utf-8", errors="replace")
                assert reconcile(port, ids) == expected_reconciliation
                print("PASS Flyway V27 unchanged, backend health UP, existing admin login and FinancialReconciliationService NORMAL")
            print(f"Recovery to verified service (checksum + restore + constraints + boot + reconciliation): {time.monotonic()-clock:.2f}s")


if __name__ == "__main__":
    main()
