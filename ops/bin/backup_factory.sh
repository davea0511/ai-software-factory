#!/usr/bin/env bash
set -Eeuo pipefail

BACKUP_DATE="$(date +%Y%m%d_%H%M%S)"
BACKUP_DIR="/srv/factory/backups/local"
TEMP_DIR="/tmp/factory_backup_${BACKUP_DATE}"
ENV_FILE="/srv/factory/.env"
RETENTION_DAYS=14

mkdir -p "$BACKUP_DIR" "$TEMP_DIR"

if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
else
  echo "CRITICAL: Cannot find $ENV_FILE" >&2
  exit 1
fi

sqlite3 /srv/factory/data/factory_state.db ".backup '${TEMP_DIR}/factory_state.db'"
docker exec vikunja-db pg_dump -U vikunja vikunja | gzip > "${TEMP_DIR}/vikunja_pg.sql.gz"
cp /srv/factory/.env "${TEMP_DIR}/factory.env"

ARCHIVE_TAR="${BACKUP_DIR}/factory_backup_${BACKUP_DATE}.tar.gz"
ARCHIVE_ENC="${ARCHIVE_TAR}.age"

tar -czf "$ARCHIVE_TAR" -C "$TEMP_DIR" .
age -r "$BACKUP_AGE_PUBLIC_KEY" -o "$ARCHIVE_ENC" "$ARCHIVE_TAR"

rm -f "$ARCHIVE_TAR"
rm -rf "$TEMP_DIR"

rclone copy "$ARCHIVE_ENC" "remote-r2:factory-backups/alma-vps/"
find "$BACKUP_DIR" -type f -name "factory_backup_*.tar.gz.age" -mtime +"$RETENTION_DAYS" -delete
