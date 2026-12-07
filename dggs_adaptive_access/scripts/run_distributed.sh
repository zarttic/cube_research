#!/usr/bin/env bash
# Distributed two-node run: partitioned storage + coordinator (node13) + worker (node14).
#
# Requirements: NODE2_PASS env, sshpass, uv on both nodes, data already prepared
# (mock + inventory + mapping + queries).
set -euo pipefail
cd "$(dirname "$0")/.."
CFG="${1:-configs/dist.yaml}"
NODE2="${NODE2:-10.136.1.14}"
NODE2_USER="${NODE2_USER:-liyajun}"
REMOTE="${NODE2_USER}@${NODE2}"
SSH=(sshpass -p "${NODE2_PASS:?set NODE2_PASS}" ssh -o StrictHostKeyChecking=no)
RSYNC_SSH="sshpass -p ${NODE2_PASS} ssh -o StrictHostKeyChecking=no"
LIMIT="${LIMIT:-}"

echo "== 1. sync code =="
rsync -az --delete -e "$RSYNC_SSH" \
  --exclude '.venv' --exclude 'data' --exclude 'results' --exclude '__pycache__' \
  --exclude '.pytest_cache' --exclude '.git' \
  src configs scripts tests pyproject.toml README.md docs "$REMOTE:dggs_adaptive_access/"

echo "== 2. partition assets on both nodes =="
PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-prepare --config "$CFG"
"${SSH[@]}" "cd dggs_adaptive_access && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-prepare --config '$CFG'"
LOCAL_CAT=$(sha256sum data/dist/catalog.json | cut -d' ' -f1)
REMOTE_CAT=$("${SSH[@]}" "cd dggs_adaptive_access && sha256sum data/dist/catalog.json | cut -d' ' -f1")
echo "catalog local=$LOCAL_CAT remote=$REMOTE_CAT"
[ "$LOCAL_CAT" = "$REMOTE_CAT" ] || { echo "catalog mismatch" >&2; exit 2; }

echo "== 3. start worker on node14 =="
"${SSH[@]}" "cd dggs_adaptive_access && \
  (pkill -f 'dggs_aa.cli dist-serve' || true); sleep 0.5; \
  mkdir -p results && \
  (nohup env PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-serve --config '$CFG' \
     > results/worker.log 2>&1 & echo \$! > results/worker.pid) && sleep 2 && cat results/worker.pid"
PYTHONPATH=src .venv/bin/python - <<EOF
import json, urllib.request
cfg = json.load(open('$CFG')) if False else None
print(json.loads(urllib.request.urlopen('http://${NODE2}:8765/health', timeout=10).read()))
EOF

cleanup() {
  "${SSH[@]}" "cd dggs_adaptive_access && (kill \$(cat results/worker.pid) 2>/dev/null || true)" || true
}
trap cleanup EXIT

echo "== 4. distributed benchmark (coordinator node13) =="
ARGS=(--config "$CFG")
if [ -n "$LIMIT" ]; then ARGS+=(--limit "$LIMIT"); fi
PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-benchmark "${ARGS[@]}"
PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-summary --config "$CFG"
echo "done: results/distributed/distributed.md"
