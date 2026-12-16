#!/usr/bin/env bash
set -Eeuo pipefail

REPO_PATH="${1:-}"
SERVICE_DIR="${2:-}"
HEALTH_URL="${3:-}"

if [[ -z "$REPO_PATH" || -z "$SERVICE_DIR" || -z "$HEALTH_URL" ]]; then
  echo "Usage: $0 <repo_path> <service_dir> <health_url>"
  exit 1
fi

ENV_FILE="/srv/factory/.env"
# shellcheck disable=SC1090
[ -f "$ENV_FILE" ] && source "$ENV_FILE"

notify() {
  local msg="$1"
  if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
    curl -s -m 10 -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      -d "chat_id=${TELEGRAM_CHAT_ID}" \
      -d "text=${msg}" \
      -d "parse_mode=Markdown" > /dev/null 2>&1 || true
  fi
}

cd "$REPO_PATH"
PREV_SHA=$(git rev-parse HEAD)

if ! git pull --ff-only origin main; then
  notify "DEPLOY FAILED: [${SERVICE_DIR}] Fast-forward pull failed."
  exit 1
fi

NEW_SHA=$(git rev-parse HEAD)
cd "$SERVICE_DIR"
if ! docker compose up -d --build; then
  git checkout "$PREV_SHA"
  docker compose up -d --build
  notify "DEPLOY CRITICAL: [${SERVICE_DIR}] Build failed. Rolled back to ${PREV_SHA}."
  exit 1
fi

sleep 15
HEALTH_CODE=$(curl -s -o /dev/null -w "%{http_code}" -m 10 "$HEALTH_URL" || echo "000")

if [ "$HEALTH_CODE" -eq 200 ]; then
  notify "DEPLOY SUCCESS: [${SERVICE_DIR}] promoted to ${NEW_SHA}."
else
  cd "$REPO_PATH" && git checkout "$PREV_SHA"
  cd "$SERVICE_DIR" && docker compose up -d --build
  notify "DEPLOY ROLLED BACK: [${SERVICE_DIR}] health check HTTP ${HEALTH_CODE}. Reverted to ${PREV_SHA}."
  exit 1
fi
