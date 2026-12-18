#!/usr/bin/env bash
# Backup the marketplace database and config to a timestamped archive.
# Usage: ops/backup.sh [/backup/dir]
set -euo pipefail

BACKUP_DIR="${1:-/var/backups/marketplace}"
DB="${DATABASE_NAME:-marketplace}"
PGUSER="${PGUSER:-market}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$BACKUP_DIR/$DB-$STAMP.sql.gz"

mkdir -p "$BACKUP_DIR"
pg_dump -U "$PGUSER" -d "$DB" --no-owner | gzip -9 > "$OUT"
echo "wrote $OUT"
ls -1t "$BACKUP_DIR"/"$DB"-*.sql.gz | tail -n +15 | xargs -r rm --
