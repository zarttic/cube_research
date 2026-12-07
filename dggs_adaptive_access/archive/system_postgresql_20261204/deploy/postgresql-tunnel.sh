#!/usr/bin/env bash
# Forward a private coordinator Unix socket to the PostgreSQL instance on w13.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
socket_dir="$root/data/run/postgresql"
worker="${WORKER13_HOST:-10.136.1.13}"
remote_socket="${SANDCUBE_POSTGRES13_SOCKET:-/tmp/opencode}/.s.PGSQL.55432"
umask 077
mkdir -p -m 700 "$socket_dir"
exec 9>"$socket_dir/lock"
flock 9
control="$socket_dir/ssh-control"
if [[ -S "$socket_dir/.s.PGSQL.55432" ]] &&
    ssh -S "$control" -O check "liyajun@$worker" >/dev/null 2>&1; then
  exit 0
fi
ssh -fNT -o BatchMode=yes -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o StreamLocalBindUnlink=yes \
  -M -S "$control" -L "$socket_dir/.s.PGSQL.55432:$remote_socket" "liyajun@$worker" 9>&-
