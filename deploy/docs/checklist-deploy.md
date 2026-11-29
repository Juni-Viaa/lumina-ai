# =============================================================================
# Lumina — Checklist Deployment Production (Debian 12)
# =============================================================================
Dokumen ini merangkum langkah deploy dan prosedur operasional setelahnya.

## 1. Variabel WAJIB di `backend/.env`

| Variabel | Keterangan |
|----------|------------|
| `DJANGO_ENV` | Harus `production` |
| `DJANGO_SECRET_KEY` | Secret key acak minimal 50 karakter |
| `DJANGO_ALLOWED_HOSTS` | Domain yang diizinkan (tanpa skema) |
| `DJANGO_SECURE_SSL_REDIRECT` | `False` (Nginx yang redirect) |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD` | Kredensial PostgreSQL |
| `CELERY_BROKER_URL` | `redis://redis:6379/0` |
| `CORS_ALLOWED_ORIGINS` | Origin frontend dengan `https://` |
| `GEMINI_API_KEY` | API key Google Gemini |
| `EMAIL_HOST_PASSWORD` | App password SMTP |

> Template: `backend/.env.production.example`

## 2. Deploy Pertama Kali (di server)

```bash
cd /opt
git clone https://github.com/USERNAME/lumina.git lumina
cd /opt/lumina

cp backend/.env.production.example backend/.env
nano backend/.env                       # isi nilai sebenarnya

./deploy/scripts/deploy.sh

# Setup awal backend
docker compose -f deploy/docker-compose.prod.yml exec backend python manage.py migrate --noinput
docker compose -f deploy/docker-compose.prod.yml exec backend python manage.py createsuperuser
docker compose -f deploy/docker-compose.prod.yml exec backend python manage.py collectstatic --noinput --clear
```

## 3. Pasang SSL Let's Encrypt

```bash
sudo certbot certonly --webroot \
  -w /opt/lumina/deploy/nginx/certbot \
  -d lumina.example.com -d www.lumina.example.com -d api.lumina.example.com \
  --email admin@lumina.example.com --agree-tos --no-eff-email

sudo /opt/lumina/deploy/scripts/renew_ssl.sh
```

Auto-renew (cron root):
```
0 3,15 * * * certbot renew --quiet --deploy-hook /opt/lumina/deploy/scripts/renew_ssl.sh
```

## 4. Update Aplikasi

```bash
cd /opt/lumina
./deploy/scripts/deploy.sh
```

## 5. Verifikasi

| Endpoint | Expected |
|----------|----------|
| `https://lumina.example.com` | Halaman login frontend |
| `https://api.lumina.example.com/health` | `{"status":"ok"}` |
| `https://api.lumina.example.com/admin/` | Django admin |
| Upload dokumen + chat streaming | SSE realtime |

```bash
docker compose -f deploy/docker-compose.prod.yml ps
docker compose -f deploy/docker-compose.prod.yml logs -f backend
docker compose -f deploy/docker-compose.prod.yml logs -f celery
```

## 6. Backup & Restore

```bash
# Backup manual
/opt/lumina/deploy/scripts/backup_db.sh
/opt/lumina/deploy/scripts/backup_media.sh

# Restore database
gunzip < /opt/lumina/backups/db_YYYYMMDD_HHMMSS.sql.gz | \
  docker exec -i lumina-postgres psql -U lumina -d lumina
```

Cron (user deploy):
```
0 2 * * * /opt/lumina/deploy/scripts/backup_db.sh >> /var/log/lumina-backup.log 2>&1
0 3 * * 0 /opt/lumina/deploy/scripts/backup_media.sh >> /var/log/lumina-backup.log 2>&1
```

## 7. Rollback

```bash
cd /opt/lumina
git log --oneline -5
git checkout <commit-sebelumnya>
./deploy/scripts/deploy.sh
```

## 8. Troubleshooting

| Gejala | Solusi |
|--------|--------|
| `ERR_TOO_MANY_REDIRECTS` | Cek `DJANGO_SECURE_SSL_REDIRECT=False` & patch `SECURE_PROXY_SSL_HEADER` di `production.py` |
| Django error saat start | `mkdir -p /opt/lumina/backend/logs` |
| SSE tidak streaming | Pastikan `proxy_buffering off` di `nginx.conf` |
| Build Next.js gagal | Cek `build.args` `NEXT_PUBLIC_*` di compose |
| Nginx gagal start | Pastikan folder `deploy/nginx/ssl/<domain>/` berisi `.pem` |
| Model AI gagal muat | Cek RAM (`free -h`) & volume `models/` |
