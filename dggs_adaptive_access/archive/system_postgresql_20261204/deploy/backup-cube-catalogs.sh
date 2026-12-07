#!/usr/bin/env bash
set -euo pipefail
target="${1:?Pass a directory for the PostgreSQL backups}"
umask 077
mkdir -p "$target"
staging="$(mktemp -d "$target/.sandcube.XXXXXXXX")"
trap 'rm -rf -- "$staging"' EXIT

dump_catalog() {
  local host="$1" catalog="$2"
  ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes "liyajun@$host" bash -s -- "$catalog" \
    > "$staging/$catalog.dump" <<'REMOTE'
set -eo pipefail
cd ~/projects/sandcube_worker
source worker.env
"$SANDCUBE_POSTGRES_BIN/pg_dump" --no-password --format=custom \
  --host="$SANDCUBE_POSTGRES_SOCKET" --port=55432 --username="$1" --dbname="$1"
REMOTE
  test -s "$staging/$catalog.dump"
}

dump_catalog "${WORKER13_HOST:-10.136.1.13}" sandcube_coord
dump_catalog "${WORKER13_HOST:-10.136.1.13}" sandcube_w13
dump_catalog "${WORKER14_HOST:-10.136.1.14}" sandcube_w14
mv -- "$staging"/*.dump "$target/"
