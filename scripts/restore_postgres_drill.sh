#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT_DIR=$(dirname "$SCRIPT_DIR")

PG_CONTAINER=${PG_CONTAINER:-agent-prod-postgres-1}
PG_USER=${PG_USER:-agent}
SOURCE_DB=${PG_DATABASE:-agent_memory}
DRILL_DB=${DRILL_DB:-agent_restore_drill}
KEEP_DRILL_DB=${KEEP_DRILL_DB:-0}
DOCKER=${DOCKER:-docker}
BACKUP_FILE=${1:-}

if [ -z "$BACKUP_FILE" ]; then
  echo "usage: $0 /path/to/backup.dump" >&2
  exit 2
fi
if [ ! -f "$BACKUP_FILE" ]; then
  echo "restore_drill: backup file not found: $BACKUP_FILE" >&2
  exit 1
fi

case "$DRILL_DB" in
  agent_restore_drill*)
    case "$DRILL_DB" in
      *[!A-Za-z0-9_]*)
        echo "restore_drill: DRILL_DB contains unsupported characters" >&2
        exit 2
        ;;
    esac
    ;;
  *)
    echo "restore_drill: DRILL_DB must start with agent_restore_drill" >&2
    exit 2
    ;;
esac
if [ "$DRILL_DB" = "$SOURCE_DB" ]; then
  echo "restore_drill: refusing to restore over the source database" >&2
  exit 2
fi

if ! command -v "$DOCKER" >/dev/null 2>&1; then
  echo "restore_drill: docker CLI not found; run this script inside WSL/Linux with Docker access" >&2
  exit 1
fi

running=$("$DOCKER" inspect -f '{{.State.Running}}' "$PG_CONTAINER" 2>/dev/null || true)
if [ "$running" != "true" ]; then
  echo "restore_drill: Postgres container '$PG_CONTAINER' is not running" >&2
  exit 1
fi

checksum_file="${BACKUP_FILE}.sha256"
if [ -f "$checksum_file" ]; then
  (cd "$(dirname "$BACKUP_FILE")" && sha256sum -c "$(basename "$checksum_file")")
else
  echo "restore_drill: warning: checksum file not found; continuing without checksum verification" >&2
fi

cleanup() {
  if [ "$KEEP_DRILL_DB" != "1" ]; then
    "$DOCKER" exec "$PG_CONTAINER" psql -U "$PG_USER" -d postgres \
      -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS \"$DRILL_DB\";" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT HUP INT TERM

started=$(date +%s)

exists=$("$DOCKER" exec "$PG_CONTAINER" psql -U "$PG_USER" -d postgres -At \
  -v ON_ERROR_STOP=1 -c "SELECT 1 FROM pg_database WHERE datname = '$DRILL_DB';")
if [ "$exists" = "1" ]; then
  "$DOCKER" exec "$PG_CONTAINER" psql -U "$PG_USER" -d postgres \
    -v ON_ERROR_STOP=1 -c "DROP DATABASE \"$DRILL_DB\";" >/dev/null
fi
"$DOCKER" exec "$PG_CONTAINER" createdb -U "$PG_USER" "$DRILL_DB"

"$DOCKER" exec -i "$PG_CONTAINER" pg_restore \
  --username "$PG_USER" \
  --dbname "$DRILL_DB" \
  --no-owner \
  --no-privileges \
  --exit-on-error < "$BACKUP_FILE"

finish() {
  table=$1
  "$DOCKER" exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$2" -At \
    -v ON_ERROR_STOP=1 -c "SELECT count(*) FROM $table;"
}

TABLES="public.agent_task public.agent_task_idempotency public.memory_turn public.memory_entry public.memory_batch langgraph.checkpoints langgraph.checkpoint_writes langgraph.checkpoint_blobs langgraph.checkpoint_migrations"

echo "table_count_check: source=$SOURCE_DB restored=$DRILL_DB"
printf '%-45s %8s %8s\n' "table" "source" "restored"
failed=0
for table in $TABLES; do
  source_count=$(finish "$table" "$SOURCE_DB")
  restored_count=$(finish "$table" "$DRILL_DB")
  printf '%-45s %8s %8s\n' "$table" "$source_count" "$restored_count"
  if [ "$source_count" != "$restored_count" ]; then
    failed=1
  fi
done

finished_at=$(date +%s)
echo "restore_seconds=$((finished_at - started))"

if [ "$failed" -ne 0 ]; then
  echo "restore_drill: FAILED: table counts differ" >&2
  exit 1
fi
echo "restore_drill: OK"
if [ "$KEEP_DRILL_DB" = "1" ]; then
  echo "restore_drill: kept database '$DRILL_DB'"
fi
