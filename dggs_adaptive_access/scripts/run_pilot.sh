#!/usr/bin/env bash
# Single-node E0 pipeline.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH=src
CFG="${1:-configs/pilot.yaml}"

.venv/bin/python -m dggs_aa.cli prepare   --config "$CFG"
.venv/bin/python -m dggs_aa.cli calibrate --config "$CFG"
.venv/bin/python -m dggs_aa.cli benchmark --config "$CFG" --experiment E0
.venv/bin/python -m dggs_aa.cli summary   --config "$CFG"
echo "done: reports/pilot.md"
