#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ "${1:-}" = "" ]; then
  echo "Usage: scripts/restore.sh <backup-dir>" >&2
  exit 1
fi
DIR="$1"
[ -f "$DIR/shelf.dump" ] || { echo "Missing $DIR/shelf.dump" >&2; exit 1; }
[ -f "$DIR/media.tar.gz" ] || { echo "Missing $DIR/media.tar.gz" >&2; exit 1; }
docker compose up -d db
docker compose stop web >/dev/null 2>&1 || true
docker compose exec -T db pg_restore -U shelf -d shelf --clean --if-exists --no-owner < "$DIR/shelf.dump"
docker compose run --rm -T --no-deps --entrypoint tar web -C /data -xzf - < "$DIR/media.tar.gz"
docker compose up -d web
echo "Restore completed from $DIR"
