#!/bin/bash
# =============================================================================
# Lumina — Salin sertifikat Let's Encrypt ke mount Nginx & restart container
# Dipanggil oleh cron certbot renew (--deploy-hook) dan bisa dijalankan manual.
# =============================================================================
set -e

LE_CERT_DIR="/etc/letsencrypt/live/lumina-ai.my.id"
NGINX_SSL="/opt/lumina/deploy/nginx/ssl"

# Certbot menyimpan SATU sertifikat SAN di folder domain pertama.
# Salin sertifikat yang sama ke kedua mount Nginx (frontend & API).
if [ -d "$LE_CERT_DIR" ]; then
    for target in lumina-ai.my.id api.lumina-ai.my.id; do
        mkdir -p "$NGINX_SSL/$target"
        cp "$LE_CERT_DIR/fullchain.pem" "$NGINX_SSL/$target/fullchain.pem"
        cp "$LE_CERT_DIR/privkey.pem"   "$NGINX_SSL/$target/privkey.pem"
        echo "[$(date)] Sertifikat disalin: $target"
    done
else
    echo "[$(date)] ERROR: sertifikat tidak ditemukan di $LE_CERT_DIR"
    exit 1
fi

docker compose -f /opt/lumina/deploy/docker-compose.prod.yml restart nginx
echo "[$(date)] Nginx di-restart."
