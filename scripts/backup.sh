#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
BACKUP_DIR="${1:-backups}"
mkdir -p "$BACKUP_DIR"
BASE="$BACKUP_DIR/$STAMP"
OUT="$BASE"
n=1
while :; do
  if mkdir "$OUT" 2>/dev/null; then
    break
  fi
  if [ ! -d "$OUT" ]; then
    echo "Could not create backup directory $OUT" >&2
    exit 1
  fi
  n=$((n + 1))
  OUT="$BASE-$n"
done
chmod 700 "$OUT"

cleanup() {
  rc=${1:-$?}
  trap - EXIT HUP INT TERM
  if [ "$rc" -ne 0 ]; then
    rm -rf "$OUT"
  fi
  exit "$rc"
}
trap 'cleanup $?' EXIT
trap 'cleanup 1' HUP INT TERM

docker compose exec -T db pg_dump -U shelf -d shelf --format=custom > "$OUT/shelf.dump"
[ -s "$OUT/shelf.dump" ] || { echo "Database backup was empty." >&2; exit 1; }
docker compose exec -T db pg_restore -f /dev/null < "$OUT/shelf.dump"
docker compose exec -T web tar -C /data -czf - media > "$OUT/media.tar.gz"
[ -s "$OUT/media.tar.gz" ] || { echo "Media backup was empty." >&2; exit 1; }
docker compose exec -T web tar -tzf - < "$OUT/media.tar.gz" >/dev/null
cp .env.example "$OUT/env.example" 2>/dev/null || true

trap - EXIT HUP INT TERM
echo "Backup written to $OUT"
echo "Store it encrypted off-server; test restore with scripts/restore.sh $OUT"
