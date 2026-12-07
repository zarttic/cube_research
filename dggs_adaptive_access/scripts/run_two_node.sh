#!/usr/bin/env bash
# Two-node E0: deterministic data on both nodes, sharded benchmark, merged report.
#
# Requirements:
#   - NODE2_PASS=<password> in the environment (never stored in this file)
#   - sshpass installed on the control node
#   - uv available on both nodes (installed under ~/.local/bin)
#
# Usage:
#   NODE2_PASS=... ./scripts/run_two_node.sh [configs/pilot.yaml]
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
CFG="${1:-configs/pilot.yaml}"
NODE2="${NODE2:-10.136.1.14}"
NODE2_USER="${NODE2_USER:-liyajun}"
REMOTE="${NODE2_USER}@${NODE2}"
RDIR="${REMOTE}:dggs_adaptive_access"
SSH=(sshpass -p "${NODE2_PASS:?set NODE2_PASS}" ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10)
RSYNC_SSH="sshpass -p ${NODE2_PASS} ssh -o StrictHostKeyChecking=no"

echo "== 1. sync code (not data/results/.venv) =="
rsync -az --delete -e "$RSYNC_SSH" \
  --exclude '.venv' --exclude 'data' --exclude 'results' --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  src configs scripts tests pyproject.toml README.md docs "$RDIR/"

echo "== 2. remote venv =="
"${SSH[@]}" "cd dggs_adaptive_access && \
  if [ ! -x .venv/bin/python ]; then \
    ~/.local/bin/uv venv --python 3.12 .venv && \
    ~/.local/bin/uv pip install --python .venv/bin/python \
      --index-url https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com \
      numpy rasterio h3 pyproj shapely pandas pyarrow pyyaml psutil pytest matplotlib; \
  fi"

echo "== 3. deterministic data on both nodes =="
PYTHONPATH=src .venv/bin/python -m dggs_aa.cli mock --config "$CFG"
"${SSH[@]}" "cd dggs_adaptive_access && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli mock --config '$CFG'"
PYTHONPATH=src .venv/bin/python -m dggs_aa.cli prepare --config "$CFG" --skip-mock
"${SSH[@]}" "cd dggs_adaptive_access && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli prepare --config '$CFG' --skip-mock"

LOCAL_HASH=$(sha256sum data/inventory/mock_manifest.json | cut -d' ' -f1)
REMOTE_HASH=$("${SSH[@]}" "cd dggs_adaptive_access && sha256sum data/inventory/mock_manifest.json | cut -d' ' -f1")
echo "manifest local=$LOCAL_HASH remote=$REMOTE_HASH"
if [ "$LOCAL_HASH" != "$REMOTE_HASH" ]; then
  echo "data manifests differ -> aborting before any performance comparison" >&2
  exit 2
fi

echo "== 4. calibrate on node13, share the model =="
PYTHONPATH=src .venv/bin/python -m dggs_aa.cli calibrate --config "$CFG"
"${SSH[@]}" "mkdir -p dggs_adaptive_access/results/calibration"
rsync -az -e "$RSYNC_SSH" results/calibration/calibration.json \
  "${RDIR}/results/calibration/calibration.json"

echo "== 5. sharded benchmark (2 nodes in parallel) =="
PYTHONPATH=src .venv/bin/python -m dggs_aa.cli benchmark --config "$CFG" \
  --experiment E0 --shard 0 --shards 2 > results/shard0.log 2>&1 &
P1=$!
"${SSH[@]}" "cd dggs_adaptive_access && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli benchmark \
  --config '$CFG' --experiment E0 --shard 1 --shards 2" > results/shard1.log 2>&1 &
P2=$!
wait $P1; S1=$?
wait $P2; S2=$?
echo "shard exits: $S1 $S2"
[ "$S1" -eq 0 ] && [ "$S2" -eq 0 ] || { echo "shard failure" >&2; exit 3; }

echo "== 6. pull remote measurements and summarize =="
mkdir -p results/raw
rsync -az -e "$RSYNC_SSH" --include 'measurements_*' --exclude '*' \
  "${RDIR}/results/raw/" results/raw/remote/
cp results/raw/remote/* results/raw/ 2>/dev/null || true
PYTHONPATH=src .venv/bin/python -m dggs_aa.cli summary --config "$CFG"
echo "done: reports/pilot.md (two-node)"
