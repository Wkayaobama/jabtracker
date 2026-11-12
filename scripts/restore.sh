#!/usr/bin/env bash
# Restore the app's database from a file made by scripts/backup.sh.
#
#   scripts/restore.sh backups/jabtracker-20261112T220000Z.archive.gz
#
# Run from the repository root with the stack up. Every collection in the
# backup REPLACES the one currently in the database; the script asks before
# doing that (set RESTORE_YES=1 to skip the question). The backend is stopped
# for the duration so nothing writes in between, then started again — on
# start it brings older data up to date by itself.
#
# Restoring onto another machine: copy your .env as well. Stored secrets can
# only be decrypted with the VAULT_SEED they were saved with; with a different
# seed the app will say so and you can simply save them again.
set -euo pipefail

cd "$(dirname "$0")/.."

if [ $# -ne 1 ] || [ ! -s "$1" ]; then
  echo "Usage: scripts/restore.sh <backup file>   (the file must exist and not be empty)" >&2
  exit 2
fi
archive="$1"

setting() {
  local name="$1" value="${!1:-}"
  if [ -z "$value" ] && [ -f .env ]; then
    value="$(sed -n "s/^${name}=//p" .env | tail -n 1)"
  fi
  printf '%s' "$value"
}

database="$(setting MONGO_DB)"
database="${database:-jabtracker}"

if [ "${RESTORE_YES:-}" != "1" ]; then
  printf "This replaces the contents of database '%s' with %s. Continue? [y/N] " "$database" "$archive"
  read -r answer
  case "$answer" in y|Y|yes|YES) ;; *) echo "Nothing was changed."; exit 1 ;; esac
fi

echo "Stopping the backend…"
docker compose stop backend > /dev/null

restart() { echo "Starting the backend…"; docker compose start backend > /dev/null; }
trap restart EXIT

docker compose exec -T mongo mongorestore --quiet --drop --archive --gzip \
  --nsInclude "${database}.*" < "$archive"

echo "Restored database '$database' from $archive"
