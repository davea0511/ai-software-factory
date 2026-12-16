#!/usr/bin/env bash
set -Eeuo pipefail

ENV_FILE="/srv/factory/.env"
STATE_FILE="/tmp/factory_health.state"
HOST="$(hostname)"

if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
else
  echo "Missing environment file: $ENV_FILE" >&2
  exit 1
fi

send_telegram() {
  local msg="$1"
  curl -s -m 10 -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    -d "chat_id=${TELEGRAM_CHAT_ID}" \
    -d "text=${msg}" \
    -d "parse_mode=Markdown" > /dev/null 2>&1 || true
}

FAILURES=()

if ! systemctl is-active --quiet factory-runner.service; then
  FAILURES+=("factory-runner.service is NOT active")
fi

VIKUNJA_STATUS=$(curl -s -o /dev/null -w "%{http_code}" -m 5 "http://127.0.0.1:3456/api/v1/info" || echo "000")
if [ "$VIKUNJA_STATUS" -ne 200 ]; then
  FAILURES+=("Vikunja API unresponsive (HTTP $VIKUNJA_STATUS on :3456)")
fi

RUNNER_PORT_CHECK=$(curl -s -o /dev/null -w "%{http_code}" -m 5 "http://127.0.0.1:8001/healthz" || echo "000")
if [ "$RUNNER_PORT_CHECK" -ne 200 ]; then
  FAILURES+=("factory_runner webhook server down (HTTP $RUNNER_PORT_CHECK on :8001)")
fi

AVAIL_RAM=$(free -m | awk '/^Mem:/{print $7}')
if [ "$AVAIL_RAM" -lt 800 ]; then
  FAILURES+=("Low Memory: ${AVAIL_RAM}MB available (< 800MB threshold)")
fi

ROOT_DISK_USAGE=$(df -h / | awk 'NR==2 {print $5}' | tr -d '%')
if [ "$ROOT_DISK_USAGE" -gt 85 ]; then
  FAILURES+=("Disk utilization critical: ${ROOT_DISK_USAGE}% used on /")
fi

PREV_STATE="OK"
[ -f "$STATE_FILE" ] && PREV_STATE=$(cat "$STATE_FILE")

if [ ${#FAILURES[@]} -gt 0 ]; then
  echo "CRITICAL" > "$STATE_FILE"
  if [ "$PREV_STATE" != "CRITICAL" ]; then
    MSG="*CRITICAL ALERT: Health Check Failure on ${HOST}*%0A%0A"
    for err in "${FAILURES[@]}"; do
      MSG="${MSG}- ${err}%0A"
    done
    send_telegram "$MSG"
  fi
else
  echo "OK" > "$STATE_FILE"
  if [ "$PREV_STATE" == "CRITICAL" ]; then
    send_telegram "*RESOLVED: Health Check Recovered on ${HOST}*%0AAll core services, memory thresholds, and disk checks are healthy."
  fi
fi
