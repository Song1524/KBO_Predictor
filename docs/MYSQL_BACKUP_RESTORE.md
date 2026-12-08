# MySQL 백업과 복원

## 백업 범위

Compose의 `db` 서비스는 MySQL 8.4를 사용하며 `mysql-data` 볼륨을 `/var/lib/mysql`에 연결한다. 컨테이너 교체는 볼륨을 보존한다. EC2나 디스크 유실, 볼륨 삭제, 잘못된 SQL 및 마이그레이션은 볼륨에 남은 데이터까지 영향을 줄 수 있다. DB와 백업을 같은 디스크에만 보관하면 호스트 장애에서 둘 다 잃을 수 있다.

논리 백업에는 애플리케이션 스키마, Flyway V1~V27 적용 이력, 사용자 잔액, 경기·예측, 배당, 포인트 원장, 정산 revision이 들어간다. 잔액은 원장과, 예측 및 배당은 경기와, 정산 결과는 경기·예측·원장과 함께 복원해야 한다. 선택한 스키마의 InnoDB 테이블을 단일 트랜잭션으로 읽는다. 일반 쓰기는 계속할 수 있으며, 백업과 Flyway 또는 다른 DDL은 겹치지 않게 운영한다. 스키마 사전 검사와 덤프 사이에도 DDL을 금지한다. 복원 훈련은 새 DB에서 V1~V27을 적용한다. 기존 환경에 Flyway baseline 이력이 있다면 해당 이력을 그대로 복원하고 같은 앱 버전으로 검증한다.

서버 계정과 권한, binlog 및 GTID는 이 백업 범위 밖이다. 뷰·트리거·루틴·이벤트가 추가되면 해당 객체의 가시성과 권한을 포함해 백업 정책을 다시 검증한다. 논리 백업은 시점 복구를 제공하지 않는다. 사용자 이메일과 비밀번호 해시가 들어 있으므로 백업 자체를 민감 데이터로 관리한다.

## 생성과 보관

운영 백업에는 Ubuntu/Linux, Python 3.10 이상, Git, Docker Compose 플러그인이 필요하다. 배포와 마이그레이션이 끝난 뒤 Compose 프로젝트 루트에서 실행한다. 백업 코드가 배포와 같은 `playball-deploy.lock`을 획득하므로 명령 바깥에 `flock`을 추가하지 않는다. 배포나 다른 백업이 진행 중이면 즉시 실패한다. 별도로 실행하는 DDL도 백업 시간과 분리한다.

```sh
set -eu
umask 077
cd /home/ubuntu/KBO_Predictor
git rev-parse HEAD
python3 --version
docker compose version
docker compose ps db
df -h "$PWD"
backup_dir="$(python3 ops/mysql_backup.py backup)"
printf '%s\n' "$backup_dir"
python3 ops/mysql_backup.py verify "$backup_dir"
(cd "$backup_dir" && sha256sum -c SHA256SUMS)
stat -c '%a %s %n' "$backup_dir" "$backup_dir"/*
```

UTC 타임스탬프가 포함된 디렉터리(권한 700)에 `kbo-mysql-<UTC>-<id>.sql.gz`와 `SHA256SUMS`(각각 600)가 생성된다. 덤프 종료 코드, gzip 스트림과 덤프 완료 줄을 확인하고 두 파일 및 임시 디렉터리를 디스크에 동기화한다. 같은 파일시스템에서 디렉터리를 rename한 뒤 상위 디렉터리 동기화가 성공하면 완료 경로를 출력한다. 중단 후 남은 `.incomplete-*`는 검증과 업로드 대상에서 제외한다. 운영 DB 비밀번호는 DB 컨테이너의 기존 환경에서 자식 프로세스에 전달한다. 명령 인자에 넣거나 셸 추적을 켜지 않는다. 호스트나 컨테이너의 특권 사용자는 프로세스 환경을 열람할 수 있다.

백업 명령이 성공한 뒤 해당 디렉터리에서 `sha256sum -c SHA256SUMS`로 교차 검증한다. 잠금 파일은 실행이 끝나도 삭제하지 않는다. 운영 파일시스템에서 동기화 오류가 발생하면 출력 경로와 오류를 조사하고 그 실행에서 생성된 파일의 업로드를 중단한다.

6시간마다 생성 및 검증을 목표로 하고, 스키마 변경 직전에 추가 백업한다. 로컬 2일과 외부 30일 보관을 시작점으로 삼는다. 외부 저장소는 별도 승인 후 비공개 S3에 암호화, 공개 차단, 버전 관리, 수명 주기를 적용한다. 업로드 권한에서 삭제를 제외하고 복구 읽기 권한을 분리한다. 각 백업에 고유한 키를 사용하고 gzip을 먼저, 체크섬을 마지막에 업로드한다. 마지막 성공 업로드 시각을 감시하고, 외부 저장소에서 내려받은 세트를 정기적으로 실제 복원한다. 체크섬은 손상 검사용이므로 저장소의 인증과 접근 제어도 필요하다. 로컬에서는 외부 업로드와 무결성을 확인한 사본만 보존 정책에 따라 정리한다.

압축본이 100 MB라면 하루 4회 기준 로컬 2일 약 0.8 GB, 외부 30일 약 12 GB다. 예산 계산 예시로 저장 단가를 GB당 월 USD 0.025로 가정하면 약 USD 0.30/월이며 요청·버전·다운로드 요금은 별도다. 운영 압축 크기와 저장 리전 단가는 적용 전에 확인한다. [S3 요금](https://aws.amazon.com/s3/pricing/) · [S3 수명 주기](https://docs.aws.amazon.com/AmazonS3/latest/userguide/intro-lifecycle-rules.html)

## 운영 자동 백업

Ubuntu에서는 cron 대신 systemd timer를 사용한다. cron은 설정이 간단하지만 서버가 꺼진 동안 놓친 실행의 보충, 서비스 상태와 종료 코드, 로그 수집을 별도로 구성해야 한다. 이 timer는 UTC 00:00, 06:00, 12:00, 18:00에 실행한다. 서버가 꺼져 여러 차례를 놓치면 기동 후 한 번 보충 실행한다. service가 실행 중이면 timer는 같은 service를 중복 기동하지 않는다. 서비스 밖에서 중복 실행하는 경우에도 상태 디렉터리의 잠금이 차단한다.

자동화는 DB 작업 동안 기존 배포 잠금을 사용한다. 잠금 경합은 30초, 60초, 120초 후에 최대 세 번 재시도한다. S3 왕복 검증 동안에는 자동화 자체의 잠금만 유지한다. S3에 SQL 압축본을 먼저, 체크섬을 마지막에 올린 뒤 두 파일을 새 임시 디렉터리로 내려받는다. 압축본의 SHA-256과 체크섬 파일이 원본과 일치하고 gzip 검증이 성공하면 마지막 성공 시각을 기록한다. S3 오류는 작업과 종료 코드만 남기며 DB·AWS 명령의 진단 원문은 기록하지 않는다.

검증 결과는 `/var/lib/playball-mysql-backup/verified.json`에 기록한다. 외부 검증 기록이 48시간 지난 로컬 백업만 후속 성공 실행에서 정리한다. 수동 백업, 미완료 파일, 외부 검증에 실패한 로컬 백업은 보존하므로 디스크가 계속 늘면 별도 확인이 필요하다. 이 작업은 S3 객체를 삭제하지 않는다. 실패한 업로드가 남긴 부분 객체는 기존 S3 수명 주기의 적용을 받는다. 첫 운영 수동 백업은 228,078바이트, 백업과 검증은 약 3초였다. 이 값은 S3 왕복을 포함한 자동 실행 시간에 대한 측정값이 아니다.

배포와 **스케줄 등록을 각각 승인한 뒤** Ubuntu에서 실행한다. 기존 `PlayballEC2SSMRole`의 `playball-mysql-backups/mysql/` 경로에 대한 PutObject·GetObject 권한을 사용한다. 파일을 설치하기 전 실제 Python과 AWS CLI가 서비스 PATH에서 확인되는지 점검한다.

```sh
cd /home/ubuntu/KBO_Predictor
sudo -u ubuntu env PATH=/usr/local/bin:/usr/bin:/bin python3 --version
sudo -u ubuntu env PATH=/usr/local/bin:/usr/bin:/bin aws --version
sudo systemd-analyze verify "$PWD"/ops/systemd/playball-mysql-backup.{service,timer}
sudo install -m 0644 ops/systemd/playball-mysql-backup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start playball-mysql-backup.service
sudo journalctl -u playball-mysql-backup.service -n 40 --no-pager
sudo -u ubuntu python3 -B ops/mysql_backup_automation.py status
sudo systemctl enable --now playball-mysql-backup.timer
```

첫 `systemctl start`부터 실제 백업과 S3 왕복 검증을 수행한다. 이 작업이 성공하고 `status`가 `OK`일 때 timer를 활성화한다. 서비스가 실패하면 journal과 종료 상태를 확인한다. 백업 성공 기록은 검증 성공 이후에만 갱신되며, 그 뒤 로컬 정리가 실패하면 서비스 오류는 남아도 방금 확인한 외부 사본의 기록은 유지한다.

```sh
systemctl list-timers playball-mysql-backup.timer --all
systemctl show playball-mysql-backup.service -p Result -p ExecMainStatus
sudo journalctl -u playball-mysql-backup.service --since today --no-pager
cd /home/ubuntu/KBO_Predictor
sudo -u ubuntu python3 -B ops/mysql_backup_automation.py status
```

`status`는 6시간 미만이면 0, 기록이 없거나 6시간 이상이면 1, 상태 파일을 읽을 수 없는 등 검사 오류면 2를 반환한다. 정규 실행과 검증이 끝나는 사이에도 짧게 1이 나올 수 있으므로 서비스 실행 상태를 함께 확인한다. 예약 실행만 중지하려면 `sudo systemctl disable --now playball-mysql-backup.timer`를 사용한다.

## 격리 복원 및 복구 결정

1. 신뢰할 수 있는 저장소에서 같은 세트의 두 파일을 격리된 복구 호스트로 가져온다. 서비스가 기존 DB에 쓰는 중이라면 실제 장애 대응 시 운영 전환 전에 쓰기를 중단하고 기존 볼륨을 보존한다.
2. 생성 시점의 코드·이미지 SHA와 DB 버전을 확인한다. 별도 권한이 필요한 S3, 운영 DB, 인증서, 메일 발송 설정은 복구 환경에 가져오지 않는다.
3. 비특권 사용자로 아래를 실행한다. 명령이 새 임시 데이터 디렉터리와 loopback 서버를 만들고, 서버 버전·포트·데이터 디렉터리를 검사한 뒤 빈 `kbo_restore` 스키마에만 복원한다. 기존 DB 주소를 받는 옵션은 없다. Enter를 누르면 임시 서버와 데이터를 폐기하므로 검증이 끝날 때까지 창을 유지한다.

```sh
python3 ops/mysql_backup.py verify /path/to/backup-set
python3 ops/mysql_backup.py restore /path/to/backup-set --mysql-bin /path/to/mysql-8.4/bin
```

4. 호환되는 백엔드 이미지 또는 JAR을 loopback에 기동한다. 명령이 출력한 포트와 임시 비밀번호 파일을 사용하고, 앱의 JDBC URL을 `jdbc:mysql://127.0.0.1:<port>/kbo_restore`, 사용자명을 `kbo_drill`로 설정한다. 모든 수집·정산·배당·정합성 스케줄러와 외부 연동은 끈다. 저장소의 훈련 스크립트에서 실행 인자를 확인할 수 있다. Flyway validate와 적용 이력, Actuator health UP을 확인한다.
5. 실제 사본의 금융 대사는 아래 복원 전용 CLI로 실행한다. 로그인 시 일일 보너스가 발생할 수 있다. 기존 관리자 비밀번호와 인증 세션은 필요하지 않다.
6. 운영 데이터 복구가 필요하면 검증 범위와 유실 가능 시간을 기록하고 별도 승인 후 새 운영 볼륨과 복구된 스키마로 전환한다. 기존 볼륨은 전환 검증이 끝날 때까지 보존한다. 애플리케이션 이미지 롤백은 실행 코드를 교체하며 데이터·마이그레이션 상태는 그대로 남는다. 스키마 호환성은 별도로 확인한다.

## 복구 목표와 로컬 훈련

### 복원 전용 읽기 전용 대사

Java 21에서 `backend` 디렉터리의 `./gradlew restoreCheckJar`로 독립 실행 JAR을 준비한다.
Windows에서는 `.\gradlew.bat restoreCheckJar`를 사용한다. 운영 배포용 `bootJar`에 CLI가 포함되지 않는다.
이 버전은 a1193a6의 Flyway V1~V27, 최대 배당 10.00, 대상별 테이블 1,000행 한도를 기준으로 한다.
백업 생성 시점의 설정과 비교하고 별도로 Flyway 체크섬 검증 및 백엔드 health 검사를 진행한다.

격리 MySQL과 CLI는 동일한 비특권 OS 사용자와 loopback 전용 네트워크에서 실행한다.
복원 명령에 `--prepare-audit`를 추가하면 가져오기가 끝난 새 서버에 무작위 비밀번호의
`kbo_audit@localhost` 계정과 복원 스키마 SELECT 권한만 생성한다. 첫 터미널을 열어 둔 채
다른 터미널에서 다음 명령을 실행한다. 인수는 첫 터미널의 `Restore audit directory` 경로다.

```sh
java -jar /path/to/kbo-predictor-0.0.1-SNAPSHOT-restore-check.jar "/path/to/kbo-mysql-isolated-..."
```

CLI는 전용 디렉터리의 포트·비밀번호 파일 및 MySQL UUID를 읽는다. JDBC URL이나 사용자명을 인자로 받지 않는다.
동일 연결의 실제 서버 정보와 권한을 검사하고 하나의 읽기 전용 반복 읽기 스냅샷에서 전체 사용자와 경기를 ID 순으로 순회한다.
출력은 범위별 대상 수, 검사 수, 상태별 개수, 실행 오류 수 및 경과 시간이다.
종료 코드 0은 두 범위 모두 1건 이상이며 전부 NORMAL인 경우, 1은 불일치·검증 불가·빈 범위, 2는 실행 오류이다.
실행 오류 시 출력된 건수는 중단 시점의 부분 집계다. 원본 데이터와 비밀번호 파일은 공유하지 않는다.
종료 후 복원 세션을 닫아 임시 서버·계정·파일을 폐기한다.

합성 회귀 검증은 JDK 21의 `java`, `jfr`, Python 및 MySQL 8.4 바이너리가 있는 환경에서
`python -B ops/test-restore-audit.py --mysql-bin <bin> --jar <앱-JAR> --audit-jar <대사-JAR>`로 실행한다.
이 테스트는 자체 임시 서버에서만 데이터를 생성한다.

### 복구 목표 및 합성 훈련 측정값

- RPO 목표는 6시간이다. 6시간 간격의 검증된 외부 백업이 성공하는 조건이며, 실패가 이어지면 마지막 사용 가능한 외부 사본 이후의 변경이 유실될 수 있다.
- RTO 초기 목표는 장애 인지 후 60분이다. 호스트 준비, 외부 다운로드, 복원과 정합성 검증, 운영 전환 시간을 포함한다.
- 분리된 MySQL 8.4 인스턴스와 합성 데이터로 월 1회 및 DB 구조 변경 후 훈련한다. 스크립트가 백업, 복원, 기동 및 검증 시간을 각각 출력한다. 합성 데이터 측정치는 운영 복구 목표와 별도로 기록한다.

2026-12-01 로컬 MySQL 8.4.13 훈련에서 압축본은 7,713바이트였다. 백업 0.14초, 체크섬 확인부터 새 MySQL의 복원까지 3.00초, 복원된 백엔드 기동 10.34초, 복원과 정합성 확인까지 총 15.30초가 걸렸다. AWS 다운로드, 운영 크기의 데이터, 운영 전환은 측정 범위에 포함되지 않았다.

```sh
python3 -B ops/test-mysql-backup.py --mysql-bin /path/to/mysql-8.4/bin --jar /path/to/kbo-predictor.jar
```

Ubuntu 러너에서는 `python3 -B ops/test-mysql-backup-safety.py`로 실제 `flock`의 경합과 해제를 검증한다. 로컬 Docker 데몬을 사용하는 일회성 러너에서 `KBO_TEST_BACKUP_COMPOSE=1 python3 -B ops/test-mysql-backup-safety.py`를 실행하면 임시 Compose 프로젝트와 합성 데이터로 실제 덤프 경로도 확인한다. 이 테스트는 생성한 임시 프로젝트와 볼륨을 종료 및 정리한다. Windows에서는 파일 동기화 실패와 네이티브 MySQL 복원을 검증할 수 있다. Linux 잠금과 디렉터리 동기화는 Ubuntu에서 검증한다.

[MySQL 8.4 mysqldump](https://dev.mysql.com/doc/refman/8.4/en/mysqldump.html)

### 자동화 장애 판독

Linux 상태 출력의 `running`은 자동화 잠금 소유자가 있다는 뜻이다. 6시간을 넘으면 실행 중에도 종료 코드 1을 유지한다. `STALE`과 `idle`이 함께 나오면 timer와 직전 서비스 종료 코드를 확인한다. 이 명령과 journal은 조회 수단이다. 운영자에게 장애를 전달하려면 별도 모니터링이 이 종료 코드를 주기적으로 수집해야 한다.

서비스는 ubuntu 사용자로 저장소 루트에서 실행된다. 운영 적용 전 같은 사용자의 Docker 소켓 접근과 AWS CLI 실행 경로, 리전, 인스턴스 메타데이터 접근을 확인한다. AWS CLI의 기본 인증 체인에서는 환경 변수와 사용자 프로필의 자격 증명이 EC2 역할보다 우선할 수 있다. 운영자가 설치 시 서비스와 같은 환경에서 `aws sts get-caller-identity --query Arn --output text`로 PlayballEC2SSMRole 사용 여부를 확인한다.

강제 종료 후 파일 잠금은 소유 프로세스들이 종료되면 해제된다. S3에 압축본만 남거나 로컬에 임시 파일이 남을 수 있다. 다음 실행은 새 세트를 만들고 실패한 백업을 보존한다. 장기 실패 시 여유 공간과 journal 보존량을 함께 점검한다. systemd의 Persistent 설정은 놓친 예약을 보충하지만 중단된 실행의 즉시 재시도를 보장하지 않는다.
