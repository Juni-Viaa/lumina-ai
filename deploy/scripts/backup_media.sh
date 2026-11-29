#!/bin/bash
# =============================================================================
# Lumina — Backup media / dokumen yang di-upload user (cron mingguan)
# =============================================================================
set -e

DATE=$(date +%Y%m%d)
BACKUP_DIR="/opt/lumina/backups"

mkdir -p "$BACKUP_DIR"

echo "[$(date)] Mulai backup media..."
tar -czf "$BACKUP_DIR/media_$DATE.tar.gz" \
    -C /opt/lumina backend/media

# Simpan hanya 30 hari terakhir
find "$BACKUP_DIR" -name "media_*.tar.gz" -mtime +30 -delete

echo "[$(date)] Backup selesai: media_$DATE.tar.gz"
