#!/usr/bin/env sh
# Set up a virtual environment and start the dashboard. Written by Roman Baranov.
# Usage: scripts/run.sh            demo, recorded data, no network
#        scripts/run.sh --live     live, read-only public data
set -eu
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install --quiet -e .
if [ "${1:-}" = "--live" ]; then
  shift
  exec .venv/bin/arb-radar serve "$@"
fi
exec .venv/bin/arb-radar serve --demo "$@"
