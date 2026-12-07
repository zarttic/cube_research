#!/usr/bin/env bash
# Start the worker-owned cluster if it is not already running.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
pg_bin="${SANDCUBE_POSTGRES_BIN:?Configure SANDCUBE_POSTGRES_BIN in worker.env}"
pg_data="${SANDCUBE_POSTGRES_DATA:?Configure SANDCUBE_POSTGRES_DATA in worker.env}"
pg_socket="${SANDCUBE_POSTGRES_SOCKET:?Configure SANDCUBE_POSTGRES_SOCKET in worker.env}"
exec 8>"$root/run/postgresql-start.lock"
flock 8
if "$pg_bin/pg_isready" -q -h "$pg_socket" -p 55432; then
  exit 0
fi
if "$pg_bin/pg_ctl" -D "$pg_data" status >/dev/null 2>&1; then
  exit 0
fi
mkdir -p "$pg_socket"
"$pg_bin/pg_ctl" -D "$pg_data" -l "$root/logs/postgresql.log" -w -t 30 \
  -o "-k $pg_socket -p 55432 -c listen_addresses=" start 8>&-
