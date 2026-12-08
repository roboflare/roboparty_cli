#!/usr/bin/env bash
# Start the offline mock rp_server used for smoke tests without hardware.
#
# The mock serves plain http/ws on loopback, so commands need --insecure-local
# and (for the CLI) any token value. Sample battery/imu frames are pushed on
# connect unless --no-telemetry is passed.
#
# Usage:
#   scripts/dev_run.sh --mock --port 9000
#   scripts/dev_run.sh --mock --port 9000 --no-telemetry
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"

exec python3 -m roboparty_cli.mock_server "$@"
