#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT_DIR=$(dirname "$SCRIPT_DIR")

PG_CONTAINER=${PG_CONTAINER:-agent-prod-postgres-1}
PG_USER=${PG_USER:-agent}
PG_DATABASE=${PG_DATABASE:-agent_memory}
BACKUP_DIR=${BACKUP_DIR:-"$ROOT_DIR/backups/postgres"}
KEEP=${KEEP:-7}
DOCKER=${DOCKER:-docker}

if ! command -v "$DOCKER" >/dev/null 2>&1; then
  echo "backup: docker CLI not found; run this script inside WSL/Linux with Docker access" >&2
  exit 1
fi

case "$KEEP" in
  ''|*[!0-9]*)
    echo "backup: KEEP must be a non-negative integer" >&2
    exit 2
    ;;
esac

running=$("$DOCKER" inspect -f '{{.State.Running}}' "$PG_CONTAINER" 2>/dev/null || true)
if [ "$running" != "true" ]; then
  echo "backup: Postgres container '$PG_CONTAINER' is not running" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR" 2>/dev/null || true

timestamp=$(date -u +%Y%m%dT%H%M%SZ)
filename="${PG_DATABASE}_${timestamp}.dump"
backup_file="$BACKUP_DIR/$filename"
partial_file="${backup_file}.partial"

cleanup() {
  rm -f "$partial_file"
}
trap cleanup EXIT HUP INT TERM

"$DOCKER" exec "$PG_CONTAINER" pg_dump \
  --username "$PG_USER" \
  --dbname "$PG_DATABASE" \
  --format=custom \
  --no-owner \
  --no-privileges > "$partial_file"

# Read the custom dump back through pg_restore so a truncated/invalid file is
# not promoted to a real backup.
"$DOCKER" exec -i "$PG_CONTAINER" pg_restore --list < "$partial_file" >/dev/null

mv "$partial_file" "$backup_file"
trap - EXIT HUP INT TERM

(
  cd "$BACKUP_DIR"
  sha256sum "$filename" > "${filename}.sha256"
)
chmod 600 "$backup_file" "${backup_file}.sha256" 2>/dev/null || true

checksum=$(cut -d' ' -f1 "${backup_file}.sha256")
size=$(wc -c < "$backup_file" | tr -d ' ')

echo "backup_file=$backup_file"
echo "sha256=$checksum"
echo "size_bytes=$size"

if [ "$KEEP" -gt 0 ]; then
  find "$BACKUP_DIR" -maxdepth 1 -type f -name '*.dump' -printf '%T@ %p\n' \
    | sort -nr \
    | tail -n +$((KEEP + 1)) \
    | cut -d' ' -f2- \
    | while IFS= read -r old_file; do
        [ -n "$old_file" ] || continue
        rm -f "$old_file" "${old_file}.sha256"
        echo "pruned=$old_file"
      done
fi
