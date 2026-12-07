#!/usr/bin/env bash
# 3-node deployment: 10.136.1.13 + 10.136.1.14 = workers, 10.136.1.16 = coordinator.
#
# Env (never stored): W13_PASS / W14_PASS / COORD_PASS
# Optional: W13, W14, COORD, LIMIT
#
# Node layouts differ on this cluster:
#   .13  ~/projects/cube_research/dggs_adaptive_access
#   .14  ~/dggs_adaptive_access
#   .16  ~/projects/cube_research/dggs_adaptive_access
# All can be overridden with PROJ13 / PROJ14 / PROJC.
set -euo pipefail
cd "$(dirname "$0")/.."

W13="${W13:-10.136.1.13}"; W14="${W14:-10.136.1.14}"; COORD="${COORD:-10.136.1.16}"
USER_NAME="${USER_NAME:-liyajun}"
P13="${PROJ13:-projects/cube_research/dggs_adaptive_access}"
P14="${PROJ14:-dggs_adaptive_access}"
PC="${PROJC:-projects/cube_research/dggs_adaptive_access}"
CFG="configs/v14/dist3.yaml"; CFG_COORD="configs/dist_coord.yaml"
LIMIT="${LIMIT:-}"

S13=(sshpass -p "${W13_PASS:?set W13_PASS}" ssh -o StrictHostKeyChecking=no "$USER_NAME@$W13")
S14=(sshpass -p "${W14_PASS:?set W14_PASS}" ssh -o StrictHostKeyChecking=no "$USER_NAME@$W14")
SC=(sshpass -p "${COORD_PASS:?set COORD_PASS}" ssh -o StrictHostKeyChecking=no "$USER_NAME@$COORD")
R13="sshpass -p ${W13_PASS} ssh -o StrictHostKeyChecking=no"
R14="sshpass -p ${W14_PASS} ssh -o StrictHostKeyChecking=no"
RC="sshpass -p ${COORD_PASS} ssh -o StrictHostKeyChecking=no"

echo "== 1. sync code =="
rsync -az --delete -e "$R13" --exclude '.venv' --exclude 'data' --exclude 'results' \
  --exclude '__pycache__' --exclude '.pytest_cache' --exclude '.git' \
  src configs scripts tests pyproject.toml README.md docs "$USER_NAME@$W13:$P13/"
rsync -az --delete -e "$R14" --exclude '.venv' --exclude 'data' --exclude 'results' \
  --exclude '__pycache__' --exclude '.pytest_cache' --exclude '.git' \
  src configs scripts tests pyproject.toml README.md docs "$USER_NAME@$W14:$P14/"
rsync -az --delete -e "$RC" --exclude '.venv' --exclude 'data' --exclude 'results' \
  --exclude '__pycache__' --exclude '.pytest_cache' --exclude '.git' \
  src configs scripts tests pyproject.toml README.md docs "$USER_NAME@$COORD:$PC/"

echo "== 2. prepare worker partitions =="
"${S13[@]}" "cd $P13 && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-prepare --config $CFG"
"${S14[@]}" "cd $P14 && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-prepare --config $CFG"
H13=$("${S13[@]}" "cd $P13 && sha256sum data/dist/catalog.json | cut -d' ' -f1")
H14=$("${S14[@]}" "cd $P14 && sha256sum data/dist/catalog.json | cut -d' ' -f1")
[ "$H13" = "$H14" ] || { echo "worker catalogs differ" >&2; exit 2; }

echo "== 3. coordinator venv + metadata + oracle copy =="
"${SC[@]}" "mkdir -p $PC/results $PC/data/dist"
"${SC[@]}" "cd $PC && if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi && \
  if ! .venv/bin/python -c 'import rasterio,h3,pandas' 2>/dev/null; then \
    .venv/bin/pip install -q -i https://mirrors.aliyun.com/pypi/simple/ \
      --trusted-host mirrors.aliyun.com numpy rasterio h3 pyproj shapely pandas \
      pyarrow pyyaml psutil pytest matplotlib; fi"
rsync -az -e "$RC" data/cog data/inventory data/queries "$USER_NAME@$COORD:$PC/data/"
rsync -az -e "$RC" results/calibration/calibration.json "$USER_NAME@$COORD:$PC/results/calibration/"
"${S13[@]}" "cat $P13/data/dist/catalog.json" | "${SC[@]}" "cat > $PC/data/dist/catalog.json"
CAT_LOCAL=$(sha256sum data/dist/catalog.json | cut -d' ' -f1)
CAT_REMOTE=$("${SC[@]}" "cd $PC && sha256sum data/dist/catalog.json | cut -d' ' -f1")
[ "$CAT_LOCAL" = "$CAT_REMOTE" ] || { echo "coordinator catalog mismatch" >&2; exit 2; }

echo "== 4. start workers =="
"${S13[@]}" "cd $P13 && (kill \$(cat results/worker.pid 2>/dev/null) 2>/dev/null || true); \
  (nohup env PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-serve --config $CFG \
     > results/worker.log 2>&1 & echo \$! > results/worker.pid)"
"${S14[@]}" "cd $P14 && (kill \$(cat results/worker.pid 2>/dev/null) 2>/dev/null || true); \
  (nohup env PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-serve --config $CFG \
     > results/worker.log 2>&1 & echo \$! > results/worker.pid)"

echo "== 5. coordinator SSH tunnels =="
"${SC[@]}" "mkdir -p ~/.local/bin"
if ! "${SC[@]}" "test -x ~/.local/bin/sshpass"; then
  sshpass -p "$COORD_PASS" scp -o StrictHostKeyChecking=no /usr/bin/sshpass "$USER_NAME@$COORD:sshp_tmp"
  "${SC[@]}" "mv ~/sshp_tmp ~/.local/bin/sshpass && chmod +x ~/.local/bin/sshpass"
fi
"${SC[@]}" " \
  (nohup ~/.local/bin/sshpass -p $W13_PASS ssh -N -o StrictHostKeyChecking=no \
     -o ExitOnForwardFailure=yes -L 18765:127.0.0.1:8765 $USER_NAME@$W13 > ~/tunnel13.log 2>&1 & echo \$! > ~/tunnel13.pid); \
  (nohup ~/.local/bin/sshpass -p $W14_PASS ssh -N -o StrictHostKeyChecking=no \
     -o ExitOnForwardFailure=yes -L 28765:127.0.0.1:8765 $USER_NAME@$W14 > ~/tunnel14.log 2>&1 & echo \$! > ~/tunnel14.pid); \
  sleep 3"
"${SC[@]}" "cd $PC && sed 's#http://10.136.1.13:8765#http://127.0.0.1:18765#; s#http://10.136.1.14:8765#http://127.0.0.1:28765#' $CFG > $CFG_COORD"
"${SC[@]}" "cd $PC && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-health --config $CFG_COORD"

cleanup() {
  "${SC[@]}" "kill \$(cat ~/tunnel13.pid ~/tunnel14.pid 2>/dev/null) 2>/dev/null || true" || true
  "${S13[@]}" "kill \$(cat $P13/results/worker.pid 2>/dev/null) 2>/dev/null || true" || true
  "${S14[@]}" "kill \$(cat $P14/results/worker.pid 2>/dev/null) 2>/dev/null || true" || true
}
trap cleanup EXIT

echo "== 6. benchmark on coordinator =="
ARGS=(--config "$CFG_COORD" --require-remote --methods B3,B5,B6,B6R,OursV2,OursV2R)
[ -n "$LIMIT" ] && ARGS+=(--limit "$LIMIT")
"${SC[@]}" "cd $PC && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-benchmark ${ARGS[*]}"
"${SC[@]}" "cd $PC && PYTHONPATH=src .venv/bin/python -m dggs_aa.cli dist-summary --config $CFG_COORD"

echo "== 7. copy results back =="
mkdir -p results/v14/distributed
rsync -az -e "$RC" "$USER_NAME@$COORD:$PC/results/v14/distributed/" results/v14/distributed/
echo "done: results/v14/distributed/distributed.md"
