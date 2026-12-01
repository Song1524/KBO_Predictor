#!/usr/bin/env bash
set -euo pipefail

cd /home/ubuntu/KBO_Predictor

deploy_sha="${1:-}"
if ! [[ "$deploy_sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Invalid deployment SHA on EC2." >&2
  exit 1
fi
echo "Requested deployment SHA: $deploy_sha"

# Hold the lock through checkout, build, and rollout, including health checks.
exec 9>"$(git rev-parse --git-path playball-deploy.lock)"
if ! flock -n 9; then
  echo "Another deployment is running on this host." >&2
  exit 1
fi

proof_dir="$(mktemp -d)"
trap 'rm -f -- "$proof_dir/"*; rmdir -- "$proof_dir"' EXIT
proof_token="$deploy_sha:${proof_dir##*/}"

wait_for_healthy() {
  local service="$1" expected_image="$2" attempts="$3"
  local container_id snapshot actual_image status health i
  for ((i = 1; i <= attempts; i++)); do
    container_id="$(docker compose ps -q "$service")"
    if [[ -z "$container_id" ]]; then
      echo "$service container not found." >&2
      return 1
    fi
    snapshot="$(docker inspect --format '{{.Image}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id")"
    read -r actual_image status health <<< "$snapshot"
    if [[ -n "$expected_image" && "$actual_image" != "$expected_image" ]]; then
      echo "$service image mismatch: expected $expected_image, got $actual_image." >&2
      return 1
    fi
    if [[ "$status" != running || "$health" == unhealthy || "$health" == none ]]; then
      echo "$service failed: state=$status, health=$health." >&2
      return 1
    fi
    if [[ "$health" == healthy ]]; then
      echo "$service healthy: container=$container_id, image=$actual_image" >&2
      printf '%s\n' "$container_id"
      return 0
    fi
    if (( i < attempts )); then sleep 5; fi
  done
  echo "$service health check timed out." >&2
  return 1
}

built_image_id() {
  local service="$1" image_id
  image_id="$(docker image inspect --format '{{.Id}}' "kbo-predictor-${service}:latest")"
  if ! [[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "Cannot determine full built image ID for $service." >&2
    return 1
  fi
  echo "Built $service image: $image_id" >&2
  printf '%s\n' "$image_id"
}

fetch_public() {
  local path="$1" destination="$2" expected_type="$3" response http_status content_type
  response="$(curl --silent --show-error --compressed --max-time 15 \
    --header 'Cache-Control: no-cache, no-store' --header 'Pragma: no-cache' \
    --output "$destination" --write-out '%{http_code} %{content_type}' \
    "https://playball.ai.kr${path}?deploy_check=$public_probe")" || return 1
  read -r http_status content_type <<< "$response"
  if [[ "$http_status" != 200 ]]; then
    echo "Public HTTPS $path returned HTTP $http_status." >&2
    return 1
  fi
  if [[ -n "$expected_type" && "$content_type" != *"$expected_type"* ]]; then
    echo "Unexpected public Content-Type for $path: $content_type." >&2
    return 1
  fi
}

verify_public() {
  local asset mime index=0
  fetch_public / "$proof_dir/public.html" text/html || return 1
  if ! cmp -s "$proof_dir/index.html" "$proof_dir/public.html"; then
    echo "Public index.html differs from the running frontend container." >&2
    return 1
  fi
  for asset in "${assets[@]}"; do
    case "$asset" in
      *.js) mime=javascript ;;
      *.css) mime=text/css ;;
    esac
    fetch_public "$asset" "$proof_dir/public-asset" "$mime" || return 1
    if ! cmp -s "$proof_dir/asset-$index" "$proof_dir/public-asset"; then
      echo "Public static file differs from the running frontend container: $asset" >&2
      return 1
    fi
    index=$((index + 1))
  done
  fetch_public /healthz "$proof_dir/public-health" "" || return 1
  grep -Fxq ok "$proof_dir/public-health" || { echo "Unexpected public frontend health response." >&2; return 1; }
  fetch_public /actuator/health "$proof_dir/public-health" json || return 1
  grep -Eq '"status"[[:space:]]*:[[:space:]]*"UP"' "$proof_dir/public-health" ||
    { echo "Unexpected public backend health response." >&2; return 1; }
  fetch_public /api/teams "$proof_dir/public-health" json || return 1
  grep -Eq '^[[:space:]]*\[' "$proof_dir/public-health" &&
    grep -Eq '"id"[[:space:]]*:' "$proof_dir/public-health" ||
    { echo "Unexpected public teams API response." >&2; return 1; }
}

deploy() {
  git fetch origin '+refs/heads/main:refs/remotes/origin/main'
  if ! git merge-base --is-ancestor "$deploy_sha" refs/remotes/origin/main; then
    echo "Deployment SHA is missing or not in origin/main history: $deploy_sha" >&2
    exit 1
  fi

  deployment_ref=refs/playball/deploy-started
  healthy_ref=refs/playball/deploy-healthy
  previous_attempt_sha="$(git rev-parse --verify --quiet "$deployment_ref" || true)"
  if [[ -n "$previous_attempt_sha" ]]; then
    previous_sha="$previous_attempt_sha"
    echo "Last rollout attempt SHA: $previous_sha"
  else
    previous_sha="$(git rev-parse --verify HEAD)"
    echo "Initial rollout baseline (existing checkout): $previous_sha"
  fi
  if ! git merge-base --is-ancestor "$previous_sha" "$deploy_sha"; then
    echo "Deployment SHA would roll back or diverge from $previous_sha." >&2
    exit 1
  fi

  protected_paths="$(git ls-tree --name-only "$deploy_sha" -- .env certbot/letsencrypt)"
  if [[ -n "$protected_paths" ]]; then
    echo "Deployment SHA tracks a protected local configuration path." >&2
    exit 1
  fi

  if ! git checkout --detach --force "$deploy_sha"; then
    echo "Could not check out deployment SHA: $deploy_sha" >&2
    exit 1
  fi
  actual_sha="$(git rev-parse --verify HEAD)"
  echo "Actual checkout SHA: $actual_sha"
  if [[ "$actual_sha" != "$deploy_sha" ]]; then
    echo "Checkout SHA mismatch: expected $deploy_sha, got $actual_sha." >&2
    exit 1
  fi

  MIN_ROOT_FREE_KB=$((2 * 1024 * 1024))
  BACKEND_ROLLBACK_IMAGE="kbo-predictor-backend:rollback"
  FRONTEND_ROLLBACK_IMAGE="kbo-predictor-frontend:rollback"

  print_root_disk_usage() {
    local label="$1"
    echo "=== ${label} ==="
    df -h /
  }

  print_container_health() {
    echo "=== Final container health ==="
    docker compose ps

    for service in db backend frontend; do
      local container_id
      local state
      local health
      container_id="$(docker compose ps -q "$service")"

      if [ -z "$container_id" ]; then
        echo "${service}: container not found"
        continue
      fi

      state="$(docker inspect --format '{{.State.Status}}' "$container_id")"
      health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}not-configured{{end}}' "$container_id")"
      echo "${service}: state=${state}, health=${health}"
    done
  }

  preserve_rollback_image() {
    local service="$1"
    local rollback_image="$2"
    local container_id
    local image_id

    container_id="$(docker compose ps -q "$service")"
    if [ -z "$container_id" ]; then
      echo "${service}: no running image to preserve for rollback."
      return
    fi

    image_id="$(docker inspect --format '{{.Image}}' "$container_id")"
    docker image tag "$image_id" "$rollback_image"
    echo "${service}: preserved ${image_id} as ${rollback_image}."
  }

  print_root_disk_usage "Root disk usage before deployment"
  echo "=== Docker disk usage before deployment ==="
  docker system df

  ROOT_AVAILABLE_KB="$(df -Pk / | awk 'NR == 2 {print $4}')"
  if [ -z "$ROOT_AVAILABLE_KB" ] || ! [[ "$ROOT_AVAILABLE_KB" =~ ^[0-9]+$ ]]; then
    echo "Cannot determine available root disk space."
    exit 1
  fi
  if [ "$ROOT_AVAILABLE_KB" -lt "$MIN_ROOT_FREE_KB" ]; then
    echo "Insufficient root disk space before Docker build."
    echo "Available: ${ROOT_AVAILABLE_KB} KiB; required: ${MIN_ROOT_FREE_KB} KiB (2 GiB)."
    echo "Deployment stopped before changing containers or pruning rollback data."
    exit 1
  fi

  echo "=== Preserve current application images for one-step rollback ==="
  healthy_sha="$(git rev-parse --verify --quiet "$healthy_ref" || true)"
  if [[ -z "$previous_attempt_sha" ]]; then
    # A pre-existing tag may be the only healthy copy after a legacy partial rollout.
    for service in backend frontend; do
      rollback_image="kbo-predictor-${service}:rollback"
      if ! docker image inspect --format '{{.Id}}' "$rollback_image" >/dev/null 2>&1; then
        preserve_rollback_image "$service" "$rollback_image"
      fi
    done
  elif [[ "$previous_attempt_sha" == "$healthy_sha" && "$previous_attempt_sha" != "$deploy_sha" ]]; then
    preserve_rollback_image backend "$BACKEND_ROLLBACK_IMAGE"
    preserve_rollback_image frontend "$FRONTEND_ROLLBACK_IMAGE"
  else
    echo "Keeping existing rollback images for a retry or an unverified previous rollout."
  fi

  echo "=== Build Docker images ==="
  docker compose build backend frontend
  backend_image="$(built_image_id backend)"
  frontend_image="$(built_image_id frontend)"

  # Record before the first container change, even if a later health check fails.
  git update-ref "$deployment_ref" "$deploy_sha"
  if [[ "$healthy_sha" == "$deploy_sha" ]]; then
    git update-ref -d "$healthy_ref" "$deploy_sha"
  fi

  echo "=== Start database and backend ==="
  docker compose up -d db backend

  echo "=== Wait for backend ==="
  wait_for_healthy db "" 36 >/dev/null
  wait_for_healthy backend "$backend_image" 36 >/dev/null
  echo "Backend health check passed."

  echo "=== Start frontend ==="
  docker compose up -d --force-recreate frontend

  echo "=== Wait for frontend ==="
  frontend_id="$(wait_for_healthy frontend "$frontend_image" 24)"
  echo "Frontend health check passed."

  echo "=== Verify public HTTPS and static files ==="
  docker cp "$frontend_id:/usr/share/nginx/html/index.html" "$proof_dir/index.html"
  asset_paths="$(grep -Eo '(src|href)="/assets/[A-Za-z0-9._-]+\.(js|css)"' "$proof_dir/index.html" |
    cut -d '"' -f 2 | sort -u)"
  mapfile -t assets <<< "$asset_paths"
  has_js=false
  has_css=false
  for index in "${!assets[@]}"; do
    case "${assets[$index]}" in
      *.js) has_js=true ;;
      *.css) has_css=true ;;
    esac
    docker cp "$frontend_id:/usr/share/nginx/html${assets[$index]}" "$proof_dir/asset-$index"
  done
  if [[ "$has_js" != true || "$has_css" != true ]]; then
    echo "Frontend index.html must reference a built JS and CSS file." >&2
    exit 1
  fi

  for i in $(seq 1 5); do
    public_probe="${proof_dir##*/}-$i"
    if verify_public; then
      echo "Public HTTPS, static files and backend proxy verified."
      break
    fi
    if [ "$i" -eq 5 ]; then
      echo "Public deployment verification failed." >&2
      exit 1
    fi
    sleep 5
  done

  print_root_disk_usage "Root disk usage before Docker cleanup"
  echo "=== Docker disk usage before cleanup ==="
  docker system df

  ROOT_USED_BEFORE_CLEANUP_KB="$(df -Pk / | awk 'NR == 2 {print $3}')"

  echo "=== Remove unused Docker build cache ==="
  docker builder prune --all --force

  echo "=== Remove dangling Docker images ==="
  # Deliberately omit --all so the two :rollback images remain available.
  docker image prune --force

  ROOT_USED_AFTER_CLEANUP_KB="$(df -Pk / | awk 'NR == 2 {print $3}')"
  ROOT_RECLAIMED_KB=$((ROOT_USED_BEFORE_CLEANUP_KB - ROOT_USED_AFTER_CLEANUP_KB))
  if [ "$ROOT_RECLAIMED_KB" -lt 0 ]; then
    ROOT_RECLAIMED_KB=0
  fi
  echo "Approximate root disk space reclaimed: ${ROOT_RECLAIMED_KB} KiB"

  print_root_disk_usage "Root disk usage after deployment and cleanup"
  echo "=== Docker disk usage after cleanup ==="
  docker system df

  wait_for_healthy db "" 1 >/dev/null
  wait_for_healthy backend "$backend_image" 1 >/dev/null
  final_frontend_id="$(wait_for_healthy frontend "$frontend_image" 1)"
  if [[ "$final_frontend_id" != "$frontend_id" ]]; then
    echo "Frontend container changed during deployment verification." >&2
    exit 1
  fi
  print_container_health
  printf '%s\n' "$proof_token" > "$proof_dir/completed"
}

# A child exiting 0 without completing the rollout cannot mark this invocation healthy.
( deploy ) </dev/null
if [[ ! -f "$proof_dir/completed" ]] || ! grep -Fxq -- "$proof_token" "$proof_dir/completed"; then
  echo "Missing or invalid deployment completion proof for $deploy_sha." >&2
  exit 1
fi
git update-ref refs/playball/deploy-healthy "$deploy_sha"
echo "=== Deployment completed ==="
