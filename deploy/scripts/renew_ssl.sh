#!/bin/bash
# =============================================================================
# Lumina — Salin sertifikat Let's Encrypt ke mount Nginx & restart container
# Dipanggil oleh cron certbot renew (--deploy-hook) dan bisa dijalankan manual.
# =============================================================================
set -e

LE_DIR="/etc/letsencrypt/live"
NGINX_SSL="/opt/lumina/deploy/nginx/ssl"

for domain in lumina.example.com api.lumina.example.com; do
    if [ -d "$LE_DIR/$domain" ]; then
        mkdir -p "$NGINX_SSL/$domain"
        cp "$LE_DIR/$domain/fullchain.pem" "$NGINX_SSL/$domain/fullchain.pem"
        cp "$LE_DIR/$domain/privkey.pem"   "$NGINX_SSL/$domain/privkey.pem"
        echo "[$(date)] Sertifikat disalin: $domain"
    else
        echo "[$(date)] WARNING: sertifikat tidak ditemukan untuk $domain"
    fi
done

docker compose -f /opt/lumina/deploy/docker-compose.prod.yml restart nginx
echo "[$(date)] Nginx di-restart."
