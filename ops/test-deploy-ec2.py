import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


repo = Path.cwd()
work = Path(tempfile.mkdtemp(prefix="deploy-sha-"))
git_executable = shutil.which("git")
bash = os.getenv("DEPLOY_TEST_BASH") or shutil.which("bash")
if not bash and os.name == "nt" and git_executable:
    git_bash = Path(git_executable).resolve().parent.parent / "bin/bash.exe"
    if git_bash.is_file():
        bash = git_bash
if not all((git_executable, bash)):
    sys.exit("Git and Bash are required. Set DEPLOY_TEST_BASH if needed.")
os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
runner = work / "runner"
runner.mkdir()
for filename in ("deploy-ec2.sh", "send-ec2-deployment.sh"):
    source = repo / "ops" / filename
    subprocess.run([bash, "-n", source.as_posix()], check=True)
    shutil.copyfile(source, runner / filename)
worker = runner / "deploy-ec2.sh"
worker_script = worker.read_text(encoding="utf-8")
assert worker_script.count("cd /home/ubuntu/KBO_Predictor") == 1
worker_script = worker_script.replace("cd /home/ubuntu/KBO_Predictor", 'cd "$LOCAL_EC2_DIR"')
marker = 'echo "Backend health check passed."'
assert worker_script.count(marker) == 1


def git(directory, *args):
    return subprocess.check_output([git_executable, "-C", directory, *args], text=True).strip()


remote_repo, publisher = work / "origin.git", work / "publisher"
remote_repo.mkdir()
publisher.mkdir()
git(remote_repo, "init", "--bare", "--initial-branch=main")
git(publisher, "init", "--initial-branch=main")
git(publisher, "config", "user.email", "deploy-test@example.invalid")
git(publisher, "config", "user.name", "Deployment test")
git(publisher, "config", "commit.gpgsign", "false")
git(publisher, "remote", "add", "origin", str(remote_repo))


def publish(value):
    (publisher / "revision").write_text(value, encoding="utf-8")
    git(publisher, "add", "revision")
    git(publisher, "commit", "-m", value)
    git(publisher, "push", "origin", "main")
    return git(publisher, "rev-parse", "HEAD")


starting = publish("base")
host = work / "ec2"
git(work, "clone", str(remote_repo), str(host))
verified = publish("CI verified")
latest = publish("new main")
(host / ".git/info/exclude").write_text(".env\ncertbot/letsencrypt/\n", encoding="utf-8")
(host / ".env").write_text("LOCAL_TEST_PLACEHOLDER=1\n", encoding="utf-8")
local_cert = host / "certbot/letsencrypt/fake-cert.pem"
local_cert.parent.mkdir(parents=True)
local_cert.write_text("local certificate placeholder", encoding="utf-8")

stubs = r"""
sudo() {
    [[ "$1 $2 $3" == '-u ubuntu -H' ]] || return 97
    shift 3
    "$@"
}
flock() {
    [[ "$*" == '-n 9' && "${MOCK_LOCK:-}" != busy ]] || return 1
    if type -P flock >/dev/null; then command flock "$@"; fi
}
git() {
    if [[ "$1" == checkout && "${MOCK_CHECKOUT:-}" == wrong ]]; then
        command git checkout --detach --force "$BASE_SHA"
        return
    fi
    command git "$@"
}
docker() {
    printf '%s\n' "$*" >> "$DOCKER_LOG"
    case "$*" in
        'compose ps -q backend') echo 'backend-container' ;;
        'compose ps -q frontend')
            if [[ "${MOCK_FRONTEND:-}" != missing ]] ||
                 ! grep -Fq 'compose up -d --force-recreate frontend' "$DOCKER_LOG"; then
                echo 'frontend-container'
            fi ;;
        'compose ps -q db') echo 'db-container' ;;
        "inspect --format {{.Image}} {{.State.Status}} "*)
            local image=1 state=running health=healthy
            case "${*: -1}" in
                backend-container)
                    case "${MOCK_BACKEND:-}" in
                        stale) image=4 ;;
                        unhealthy) health=unhealthy ;;
                    esac ;;
                frontend-container)
                    image=2
                    case "${MOCK_FRONTEND:-}" in
                        stale) image=3 ;;
                        exited) state=exited ;;
                        unhealthy) health=unhealthy ;;
                    esac ;;
                db-container) image=6 ;;
            esac
            printf 'sha256:%064d %s %s\n' "$image" "$state" "$health" ;;
        'inspect --format {{.Image}} '*) echo 'running-image' ;;
        'inspect --format {{.State.Status}} '*) echo running ;;
        'inspect --format {{if .State.Health}} '*) echo healthy ;;
        'inspect --format {{if .State.Health}}{{.State.Health.Status}}{{else}}not-configured{{end}} '*) echo healthy ;;
        'compose build backend frontend') [[ "${MOCK_BUILD:-}" != fail ]] ;;
        'image inspect --format {{.Id}} kbo-predictor-backend:latest') printf 'sha256:%064d\n' 1 ;;
        'image inspect --format {{.Id}} kbo-predictor-frontend:latest') printf 'sha256:%064d\n' 2 ;;
        'image inspect --format {{.Id}} kbo-predictor-'*':rollback') [[ "${MOCK_LEGACY_IMAGES:-}" == present ]] ;;
        'cp frontend-container:/usr/share/nginx/html/index.html '*) fixture_html > "$3" ;;
        'cp frontend-container:/usr/share/nginx/html/assets/app.js '*) printf 'new javascript\n' > "$3" ;;
        'cp frontend-container:/usr/share/nginx/html/assets/app.css '*) printf 'new css\n' > "$3" ;;
        'compose exec '*) echo 'Unexpected Docker exec' >&2; return 97 ;;
        'compose up -d --force-recreate frontend')
            [[ "${MOCK_FRONTEND:-}" != up-fail ]] || return 1 ;;
    esac
}
fixture_html() {
    printf '<script src="/assets/app.js"></script><link href="/assets/app.css">\n'
}
curl() {
    local destination url path mime
    while (( $# )); do
        case "$1" in
            --output) destination=$2; shift ;;
            https://playball.ai.kr/*) url=$1 ;;
        esac
        shift
    done
    [[ "$url" == *'?deploy_check='* && -n "$destination" ]] || return 97
    path="${url%%\?*}"
    case "${path#https://playball.ai.kr}" in
        /)
            mime=text/html
            if [[ "${MOCK_PUBLIC:-}" == old ]]; then
                printf 'previous html\n' > "$destination"
            else
                fixture_html > "$destination"
            fi ;;
        /assets/app.js)
            if [[ "${MOCK_PUBLIC:-}" == missing ]]; then printf 404; return 0; fi
            mime=application/javascript
            if [[ "${MOCK_PUBLIC:-}" == mismatched-asset ]]; then
                printf 'old javascript\n' > "$destination"
            else
                printf 'new javascript\n' > "$destination"
            fi ;;
        /assets/app.css) mime=text/css; printf 'new css\n' > "$destination" ;;
        /healthz) mime=application/octet-stream; echo ok > "$destination" ;;
        /actuator/health) mime=application/json; echo '{"status":"UP"}' > "$destination" ;;
        /api/teams)
            mime=application/json
            if [[ "${MOCK_PUBLIC:-}" == bad-proxy ]]; then
                printf '<html></html>\n' > "$destination"
            else
                echo '[{"id":1}]' > "$destination"
            fi ;;
        *) return 97 ;;
    esac
    printf '200 %s' "$mime"
}
sleep() { :; }
df() { printf 'Filesystem 1024-blocks Used Available Capacity Mounted\nlocal 9000000 100 8999900 1%% /\n'; }
jq() {
    [[ "$1 $2 $3" == '-n --arg command' ]] || return 97
    "$TEST_PYTHON" -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]], "executionTimeout": ["1800"]}))' "$4"
}
aws() {
    printf '%s\n' "$1 $2" >> "$SSM_LOG"
    [[ "$1 $2" == 'ssm send-command' ]] || return 97
    while (( $# > 1 )); do
        if [[ "$1" == --parameters ]]; then
            command_script="$("$TEST_PYTHON" -c 'import json,sys; print(json.loads(sys.argv[1])["commands"][0])' "$2")"
            bash -c "$command_script" >&2 || return "$?"
            printf 'local-command-id\n'
            return
        fi
        shift
    done
    return 97
}
export -f sudo flock git docker fixture_html curl sleep df jq aws
"""
sender_file = work / "send.sh"
sender_file.write_text(stubs + '\nbash "$(dirname "$0")/runner/send-ec2-deployment.sh"\n', encoding="utf-8", newline="\n")
docker_log = work / "docker.log"
ssm_log = work / "ssm.log"
output = work / "github-output"
env = {
    **os.environ,
    "LOCAL_EC2_DIR": host.as_posix(),
    "DOCKER_LOG": docker_log.as_posix(),
    "SSM_LOG": ssm_log.as_posix(),
    "TEST_OLD_PROOF": (work / "previous-completion").as_posix(),
    "TEST_PYTHON": Path(sys.executable).as_posix(),
    "GITHUB_OUTPUT": output.as_posix(),
    "EC2_INSTANCE_ID": "local-only",
    "BASE_SHA": starting,
    "MSYS2_ARG_CONV_EXCL": "*",
}


def run(label, sha, want_success, expected, *, docker_calls=False, rollout=None, tags=None,
        ssm=True, mutation=None, frontend_rollout=None, **overrides):
    script = worker_script
    if mutation:
        script = script.replace(marker, marker + "\n  " + mutation, 1)
    worker.write_text(script, encoding="utf-8", newline="\n")
    docker_log.write_text("", encoding="utf-8")
    ssm_log.write_text("", encoding="utf-8")
    completed = subprocess.run(
        [bash, sender_file.as_posix()],
        env={**env, "DEPLOY_SHA": sha, **overrides},
        capture_output=True,
        text=True,
    )
    log = completed.stdout + completed.stderr
    assert (completed.returncode == 0) == want_success, (label, log)
    assert expected in log, (label, log)
    assert bool(ssm_log.stat().st_size) == ssm, (label, log)
    assert bool(docker_log.stat().st_size) == docker_calls, (label, log)
    docker_trace = docker_log.read_text()
    assert ("compose up -d db backend" in docker_trace) == (docker_calls if rollout is None else rollout)
    if frontend_rollout is not None:
        assert ("compose up -d --force-recreate frontend" in docker_trace) == frontend_rollout
    if tags is not None:
        assert docker_trace.count("image tag ") == tags, (label, docker_trace)
    assert (host / ".env").read_text() == "LOCAL_TEST_PLACEHOLDER=1\n"
    assert local_cert.read_text() == "local certificate placeholder"
    print(f"PASS {label}")


run("invalid SHA before SSM", "origin/main", False, "Invalid deployment SHA.", ssm=False)
run("missing commit", "f" * 40, False, "missing or not in origin/main history")
run("lock contention", verified, False, "Another deployment is running", MOCK_LOCK="busy")
index_lock = host / ".git/index.lock"
index_lock.touch(exist_ok=False)
try:
    run("checkout failure (real Git index lock)", verified, False, "Could not check out")
finally:
    index_lock.unlink()
run("checkout mismatch", verified, False, "Checkout SHA mismatch", MOCK_CHECKOUT="wrong")
assert git(host, "rev-parse", "HEAD") == starting
run("first build failure; containers are unchanged", verified, False,
    "=== Build Docker images ===", docker_calls=True, rollout=False, tags=2, MOCK_BUILD="fail")
run("main advances after CI; deploy only verified SHA", verified, True,
    f"Actual checkout SHA: {verified}", docker_calls=True, tags=2)
assert git(host, "rev-parse", "HEAD") == verified
assert subprocess.run([git_executable, "-C", host, "symbolic-ref", "--quiet", "HEAD"]).returncode == 1
assert git(host, "rev-parse", "refs/remotes/origin/main") == latest
assert git(host, "rev-parse", "refs/playball/deploy-healthy") == verified
run("docker build failure leaves rollout marker unchanged", latest, False,
    "=== Build Docker images ===", docker_calls=True, rollout=False, tags=2, MOCK_BUILD="fail")
assert git(host, "rev-parse", "refs/playball/deploy-started") == verified
run("newer deployment starts; fails a later health check", latest, False,
    "frontend failed: state=running, health=unhealthy", docker_calls=True, tags=2, MOCK_FRONTEND="unhealthy")
assert git(host, "rev-parse", "refs/playball/deploy-started") == latest
assert git(host, "rev-parse", "refs/playball/deploy-healthy") == verified
run("older rerun cannot replace newer attempted release", verified, False, "would roll back")
new_candidate = publish("new candidate after failed rollout")
run("new SHA after failed rollout keeps the last healthy rollback images", new_candidate, False,
    "Keeping existing rollback images", docker_calls=True, rollout=False, tags=0, MOCK_BUILD="fail")
run("same SHA retry", latest, True, f"Actual checkout SHA: {latest}", docker_calls=True, tags=0)
assert git(host, "rev-parse", "refs/playball/deploy-healthy") == latest
run("previously healthy SHA fails on redeploy", latest, False,
    "frontend failed: state=running, health=unhealthy", docker_calls=True, tags=0, MOCK_FRONTEND="unhealthy")
run("next SHA cannot replace rollback tags after same-SHA health failure", new_candidate, False,
    "Keeping existing rollback images", docker_calls=True, rollout=False, tags=0, MOCK_BUILD="fail")
for path in (".env", "certbot/letsencrypt/fake-cert.pem"):
    tracked_path = publisher / path
    tracked_path.parent.mkdir(parents=True, exist_ok=True)
    tracked_path.write_text("tracked test fixture", encoding="utf-8")
    git(publisher, "add", "-f", path)
    protected = publish(f"tracks {path}")
    run(f"reject tracked protected path {path}", protected, False, "tracks a protected local configuration path")
    tracked_path.unlink()
    git(publisher, "add", "-u", path)
    publish(f"removes {path}")
git(publisher, "switch", "-c", "side")
(publisher / "revision").write_text("not on main", encoding="utf-8")
git(publisher, "commit", "-am", "side")
side = git(publisher, "rev-parse", "HEAD")
git(host, "fetch", str(publisher), "side")
run("existing commit outside main history", side, False, "missing or not in origin/main history")
git(publisher, "switch", "main")
candidate = publish("full deployment")
for failure, message in (
    ("stale", "backend image mismatch"),
    ("unhealthy", "backend failed: state=running, health=unhealthy"),
):
    run(f"invalid backend container: {failure}", candidate, False, message,
        docker_calls=True, frontend_rollout=False, tags=0, MOCK_BACKEND=failure)
run("child drains stdin without consuming the deployment script", candidate, True,
    "=== Deployment completed ===", docker_calls=True, frontend_rollout=True, tags=0,
    mutation='cat >/dev/null; printf "%s\\n" "$proof_token" > "$TEST_OLD_PROOF"')
assert git(host, "rev-parse", "refs/playball/deploy-healthy") == candidate
for name, mutation in (
    ("early exit 0 skips frontend and fails without completion proof", "exit 0"),
    ("same-SHA completion proof from an older invocation is rejected", 'cp "$TEST_OLD_PROOF" "$proof_dir/completed"; exit 0'),
):
    run(name, candidate, False, "Missing or invalid deployment completion proof",
        docker_calls=True, frontend_rollout=False, tags=0, mutation=mutation)
    assert subprocess.run(
        [git_executable, "-C", host, "show-ref", "--verify", "--quiet", "refs/playball/deploy-healthy"]
    ).returncode == 1
run("frontend compose up failure leaves partial deployment", candidate, False,
    "=== Start frontend ===", docker_calls=True, frontend_rollout=True, tags=0, MOCK_FRONTEND="up-fail")
for failure, message in (
    ("stale", "frontend image mismatch"),
    ("missing", "frontend container not found"),
    ("exited", "frontend failed: state=exited"),
):
    run(f"invalid frontend container: {failure}", candidate, False, message,
        docker_calls=True, frontend_rollout=True, tags=0, MOCK_FRONTEND=failure)
for failure, message in (
    ("old", "Public index.html differs"),
    ("missing", "returned HTTP 404"),
    ("mismatched-asset", "Public static file differs"),
    ("bad-proxy", "Unexpected public teams API response"),
):
    run(f"invalid public HTTPS deployment: {failure}", candidate, False, message,
        docker_calls=True, frontend_rollout=True, tags=0, MOCK_PUBLIC=failure)
assert subprocess.run(
    [git_executable, "-C", host, "show-ref", "--verify", "--quiet", "refs/playball/deploy-healthy"]
).returncode == 1
followup = publish("follow-up after partial deployment")
run("follow-up after partial deployment retains rollback tags and succeeds", followup, True,
    "Public HTTPS, static files and backend proxy verified.", docker_calls=True, frontend_rollout=True, tags=0)
assert git(host, "rev-parse", "refs/playball/deploy-healthy") == followup
git(host, "update-ref", "-d", "refs/playball/deploy-started")
git(host, "update-ref", "-d", "refs/playball/deploy-healthy")
run("existing legacy rollback images are preserved without deployment refs", followup, True,
    "=== Deployment completed ===", docker_calls=True, tags=0, MOCK_LEGACY_IMAGES="present")
print("Bash syntax valid; checkout/ancestry exercised with real Git.")
