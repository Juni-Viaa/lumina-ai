#!/bin/bash
# =============================================================================
# Lumina — Deploy / Update script (dijalankan DI SERVER, bukan di laptop)
# =============================================================================
set -e

APP_DIR="/opt/lumina"
COMPOSE="docker compose -f deploy/docker-compose.prod.yml"

cd "$APP_DIR"

echo "=== [1/7] Pull kode terbaru dari GitHub ==="
git pull origin main

echo "=== [2/7] Buat folder yang tidak ikut ter-clone (gitignored) ==="
mkdir -p backend/logs backend/media backend/staticfiles \
         models data/postgres data/redis data/celerybeat \
         deploy/nginx/ssl deploy/nginx/certbot backups

echo "=== [3/7] Siapkan file environment production ==="
if [ ! -f backend/.env ]; then
    cp backend/.env.production.example backend/.env
    echo ">>> backend/.env baru dibuat. WAJIB diisi sebelum deploy lanjut!"
    echo ">>> Jalankan: nano backend/.env"
    exit 1
fi

echo "=== [4/7] Siapkan sertifikat placeholder (jika belum ada) ==="
# Nginx tidak bisa start tanpa file certificate. Buat self-signed sementara,
# nanti diganti certbot melalui renew_ssl.sh / certonly webroot.
for domain in lumina.example.com api.lumina.example.com; do
    cert_dir="deploy/nginx/ssl/$domain"
    if [ ! -f "$cert_dir/fullchain.pem" ]; then
        mkdir -p "$cert_dir"
        openssl req -x509 -nodes -days 1 -newkey rsa:2048 \
            -keyout "$cert_dir/privkey.pem" \
            -out "$cert_dir/fullchain.pem" \
            -subj "/CN=$domain"
        echo ">>> Placeholder certificate dibuat untuk $domain"
    fi
done

echo "=== [5/7] Pastikan script executable ==="
chmod +x deploy/scripts/*.sh backend/entrypoint.prod.sh

echo "=== [6/7] Build & jalankan container ==="
$COMPOSE up -d --build

echo "=== [7/7] Status container ==="
$COMPOSE ps

echo ""
echo "=== Deploy selesai ==="
echo "Jika deploy PERTAMA KALI, jalankan:"
echo "  $COMPOSE exec backend python manage.py migrate --noinput"
echo "  $COMPOSE exec backend python manage.py createsuperuser"
echo "  $COMPOSE exec backend python manage.py collectstatic --noinput --clear"
echo ""
echo "Lalu pasang SSL asli dengan:"
echo "  sudo certbot certonly --webroot -w /opt/lumina/deploy/nginx/certbot \\"
echo "    -d lumina.example.com -d www.lumina.example.com -d api.lumina.example.com"
echo "  /opt/lumina/deploy/scripts/renew_ssl.sh"
