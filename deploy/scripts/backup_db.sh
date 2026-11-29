#!/bin/bash
# =============================================================================
# Lumina — Backup database PostgreSQL (dijalankan via cron harian)
# =============================================================================
set -e

DATE=$(date +%Y%m%d_%H%M%S)
BACKUP_DIR="/opt/lumina/backups"

mkdir -p "$BACKUP_DIR"

echo "[$(date)] Mulai backup database..."
docker exec lumina-postgres \
    pg_dump -U lumina -d lumina > "$BACKUP_DIR/db_$DATE.sql"

gzip "$BACKUP_DIR/db_$DATE.sql"

# Simpan hanya 7 hari terakhir
find "$BACKUP_DIR" -name "db_*.sql.gz" -mtime +7 -delete

echo "[$(date)] Backup selesai: db_$DATE.sql.gz"
