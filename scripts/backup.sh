#!/usr/bin/env bash
# Back up the app's database to a single compressed file.
#
#   scripts/backup.sh                     -> backups/jabtracker-<UTC time>.archive.gz
#   scripts/backup.sh /path/to/file.gz    -> that file
#
# Run from the repository root while the stack is up (the backend may keep
# running). The file contains everything the app stores: targets, jobs and
# their history, scan sessions, uploaded documents, agent settings and the
# encrypted secrets.
#
# It does NOT contain .env. Keep a copy of .env — VAULT_SEED above all —
# somewhere safe: secrets in a backup can only be decrypted with the
# VAULT_SEED they were saved with.
set -euo pipefail

cd "$(dirname "$0")/.."

setting() {  # value of NAME from the environment, else from .env, else empty
  local name="$1" value="${!1:-}"
  if [ -z "$value" ] && [ -f .env ]; then
    value="$(sed -n "s/^${name}=//p" .env | tail -n 1)"
  fi
  printf '%s' "$value"
}

database="$(setting MONGO_DB)"
database="${database:-jabtracker}"
output="${1:-backups/${database}-$(date -u +%Y%m%dT%H%M%SZ).archive.gz}"

mkdir -p "$(dirname "$output")"
partial="${output}.partial"
trap 'rm -f "$partial"' EXIT

docker compose exec -T mongo mongodump --quiet --db "$database" --archive --gzip > "$partial"

if [ ! -s "$partial" ]; then
  echo "Backup failed: mongodump produced no data (is the stack running? is MONGO_DB right?)" >&2
  exit 1
fi
mv "$partial" "$output"
trap - EXIT
echo "Backed up database '$database' to $output ($(du -h "$output" | cut -f1))"
echo "Remember: .env (VAULT_SEED) is not in this file — keep a copy of it too."
