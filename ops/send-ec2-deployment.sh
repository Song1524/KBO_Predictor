#!/usr/bin/env bash
set -euo pipefail

if ! [[ "${DEPLOY_SHA:-}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Invalid deployment SHA." >&2
  exit 1
fi
echo "CI-verified deployment SHA: $DEPLOY_SHA"

# The heredoc only transports text. Bash parses that text as an argument on EC2.
DEPLOY_SCRIPT="$(
  printf "set -- '%s'\n" "$DEPLOY_SHA"
  cat <<'SSM'
set -eu
deploy_body="$(cat <<'PLAYBALL_DEPLOY_SCRIPT'
SSM
  cat "$(dirname "$0")/deploy-ec2.sh"
  cat <<'SSM'
PLAYBALL_DEPLOY_SCRIPT
)"
sudo -u ubuntu -H bash -c "$deploy_body" -- "$1" </dev/null
SSM
)"

PARAMETERS="$(jq -n \
  --arg command "$DEPLOY_SCRIPT" \
  '{commands: [$command], executionTimeout: ["1800"]}')"

COMMAND_ID="$(aws ssm send-command \
  --instance-ids "$EC2_INSTANCE_ID" \
  --document-name "AWS-RunShellScript" \
  --comment "Deploy KBO_Predictor from GitHub Actions" \
  --timeout-seconds 1800 \
  --parameters "$PARAMETERS" \
  --query 'Command.CommandId' \
  --output text)"

test -n "$COMMAND_ID" && test "$COMMAND_ID" != None || { echo "SSM Command ID is empty."; exit 1; }
echo "SSM Command ID: $COMMAND_ID"
echo "command_id=$COMMAND_ID" >> "$GITHUB_OUTPUT"
