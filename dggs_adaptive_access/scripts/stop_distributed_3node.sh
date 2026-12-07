#!/usr/bin/env bash
# Stop workers (.13/.14) and coordinator SSH tunnels (.16).
set -euo pipefail
W13="${W13:-10.136.1.13}"; W14="${W14:-10.136.1.14}"; COORD="${COORD:-10.136.1.16}"
P13="${PROJ13:-projects/cube_research/dggs_adaptive_access}"
P14="${PROJ14:-dggs_adaptive_access}"
sshpass -p "${W13_PASS:?}" ssh -o StrictHostKeyChecking=no liyajun@$W13 "kill \$(cat $P13/results/worker.pid 2>/dev/null) 2>/dev/null || true"
sshpass -p "${W14_PASS:?}" ssh -o StrictHostKeyChecking=no liyajun@$W14 "kill \$(cat $P14/results/worker.pid 2>/dev/null) 2>/dev/null || true"
sshpass -p "${COORD_PASS:?}" ssh -o StrictHostKeyChecking=no liyajun@$COORD "kill \$(cat ~/tunnel13.pid ~/tunnel14.pid 2>/dev/null) 2>/dev/null || true"
echo stopped
