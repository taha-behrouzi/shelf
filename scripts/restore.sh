#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
if [ "${1:-}" = "" ]; then
  echo "Usage: scripts/restore.sh <backup-dir>" >&2
  exit 1
fi
DIR="$1"
for file in shelf.dump media.tar.gz; do
  if [ ! -f "$DIR/$file" ]; then
    echo "Missing $DIR/$file" >&2
    exit 1
  fi
  if [ ! -s "$DIR/$file" ]; then
    echo "Empty backup file: $DIR/$file" >&2
    exit 1
  fi
done

SUFFIX="$(date -u +%s)_$$"
TEMP_DB="shelf_restore_${SUFFIX}"
TEMP_DB_CREATED=0
OLD_DB=""
DB_SWAPPED=0
COMMITTED=0
WEB_STOPPED=0
WEB_RESTART_ALLOWED=1

db_psql() {
  docker compose exec -T db psql -U shelf -d postgres -v ON_ERROR_STOP=1 "$@"
}

cleanup() {
  rc=${1:-$?}
  trap - EXIT HUP INT TERM
  if [ "$rc" -ne 0 ]; then
    echo "Restore failed; rolling back where possible." >&2
    if [ "$COMMITTED" -eq 0 ]; then
      rollback_ok=1
      if [ "$DB_SWAPPED" -eq 1 ]; then
        if ! db_psql -c 'DROP DATABASE IF EXISTS "shelf" WITH (FORCE)' >/dev/null 2>&1; then
          rollback_ok=0
        fi
        if [ -n "$OLD_DB" ]; then
          if db_psql -c "ALTER DATABASE \"$OLD_DB\" RENAME TO shelf" >/dev/null 2>&1; then
            OLD_DB=""
          else
            rollback_ok=0
          fi
        fi
        DB_SWAPPED=0
      elif [ -n "$OLD_DB" ]; then
        if db_psql -c "ALTER DATABASE \"$OLD_DB\" RENAME TO shelf" >/dev/null 2>&1; then
          OLD_DB=""
        else
          rollback_ok=0
        fi
      fi
      if [ "$TEMP_DB_CREATED" -eq 1 ] && [ -n "$TEMP_DB" ]; then
        if ! db_psql -c "DROP DATABASE IF EXISTS \"$TEMP_DB\" WITH (FORCE)" >/dev/null 2>&1; then
          rollback_ok=0
        fi
        TEMP_DB_CREATED=0
      fi
      if [ "$rollback_ok" -eq 0 ]; then
        echo "ERROR: rollback was incomplete; inspect PostgreSQL databases manually." >&2
      elif [ "$WEB_STOPPED" -eq 1 ]; then
        if [ "$WEB_RESTART_ALLOWED" -eq 1 ]; then
          docker compose up -d web >/dev/null 2>&1 || true
        else
          echo "Web service left stopped because media restore did not complete." >&2
        fi
      fi
    elif [ -n "$OLD_DB" ]; then
      db_psql -c "DROP DATABASE IF EXISTS \"$OLD_DB\" WITH (FORCE)" >/dev/null 2>&1 || true
    fi
  fi
  exit "$rc"
}
trap 'cleanup $?' EXIT
trap 'cleanup 1' HUP INT TERM

docker compose up -d db
i=0
until docker compose exec -T db pg_isready -U shelf -d shelf >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -ge 60 ]; then
    echo "Database did not become ready in time." >&2
    exit 1
  fi
  sleep 1
done

if ! docker compose exec -T db pg_restore -f /dev/null < "$DIR/shelf.dump"; then
  echo "Invalid or corrupt database backup: $DIR/shelf.dump" >&2
  exit 1
fi
MEDIA_SCRIPT=$(cat scripts/restore_media.py)
if ! docker compose run --rm -T --no-deps --entrypoint python web -c "$MEDIA_SCRIPT" validate < "$DIR/media.tar.gz" >/dev/null; then
  echo "Invalid or corrupt media backup: $DIR/media.tar.gz" >&2
  exit 1
fi

WEB_WAS_RUNNING=0
if docker compose ps --status running --services 2>/dev/null | grep -qx web; then
  WEB_WAS_RUNNING=1
fi
docker compose stop web >/dev/null 2>&1 || true
WEB_STOPPED=$WEB_WAS_RUNNING

docker compose exec -T db createdb -U shelf "$TEMP_DB"
TEMP_DB_CREATED=1
docker compose exec -T db pg_restore -U shelf -d "$TEMP_DB" \
  --no-owner --exit-on-error --single-transaction < "$DIR/shelf.dump"
REVISION_COUNT=$(docker compose exec -T db psql -U shelf -d "$TEMP_DB" \
  -v ON_ERROR_STOP=1 -tAc "SELECT count(*) FROM alembic_version")
CORE_TABLE_COUNT=$(docker compose exec -T db psql -U shelf -d "$TEMP_DB" \
  -v ON_ERROR_STOP=1 -tAc "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename IN ('alembic_version','users','stores','products')")
if [ "$REVISION_COUNT" -lt 1 ] || [ "$CORE_TABLE_COUNT" -ne 4 ]; then
  echo "Database backup does not look like a Shelf database." >&2
  exit 1
fi

db_psql -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'shelf' AND pid <> pg_backend_pid()" >/dev/null
OLD_DB_NAME="shelf_prerestore_${SUFFIX}"
if [ "$(db_psql -tAc "SELECT 1 FROM pg_database WHERE datname = 'shelf'")" = "1" ]; then
  db_psql -c "ALTER DATABASE \"shelf\" RENAME TO \"$OLD_DB_NAME\""
  OLD_DB="$OLD_DB_NAME"
fi
db_psql -c "ALTER DATABASE \"$TEMP_DB\" RENAME TO \"shelf\""
DB_SWAPPED=1
TEMP_DB_CREATED=0
TEMP_DB=""

WEB_RESTART_ALLOWED=0
docker compose run --rm -T --no-deps --entrypoint python web -c "$MEDIA_SCRIPT" restore < "$DIR/media.tar.gz"
COMMITTED=1
WEB_RESTART_ALLOWED=1

if [ -n "$OLD_DB" ]; then
  if db_psql -c "DROP DATABASE IF EXISTS \"$OLD_DB\" WITH (FORCE)" >/dev/null 2>&1; then
    OLD_DB=""
  else
    echo "Warning: restore succeeded, but previous database $OLD_DB could not be dropped." >&2
    OLD_DB=""
  fi
fi
docker compose up -d web
i=0
until docker compose exec -T web python -c "import urllib.request; response = urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2); raise SystemExit(0 if response.status == 200 else 1)" >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -ge 60 ]; then
    echo "Web service did not become healthy after restore." >&2
    exit 1
  fi
  sleep 1
done
echo "Restore completed from $DIR"
