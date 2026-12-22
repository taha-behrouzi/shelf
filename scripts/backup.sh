#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
BACKUP_DIR="${1:-backups}"
OUT="$BACKUP_DIR/$STAMP"
mkdir -p "$OUT"
chmod 700 "$OUT"
docker compose exec -T db pg_dump -U shelf -d shelf --format=custom > "$OUT/shelf.dump"
[ -s "$OUT/shelf.dump" ] || { echo "Database backup was empty." >&2; exit 1; }
docker compose exec -T web tar -C /data -czf - media > "$OUT/media.tar.gz"
[ -s "$OUT/media.tar.gz" ] || { echo "Media backup was empty." >&2; exit 1; }
cp .env.example "$OUT/env.example" 2>/dev/null || true
echo "Backup written to $OUT"
echo "Store it encrypted off-server; test restore with scripts/restore.sh $OUT"
