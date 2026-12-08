#!/bin/bash
# Run a broker-trading command inside the backend container, with a timestamped log line.
# Usage: ./scripts/trading.sh <status|propose|submit|sync [--eod]|reconcile|approve ID|reject ID|kill on|off|check>
# See scripts/crontab.txt for the schedule and docs/ROLLOUT.md for the rollout.
set -uo pipefail
cd "$(dirname "$0")/.."
echo "[$(date -Iseconds)] trading $*"
# One trading job at a time: they share one IBKR client ID, and IBKR refuses a second
# connection with the same ID. A job that starts while another runs waits up to 5 minutes.
flock -w 300 /var/tmp/nestleap-trading.lock docker compose exec -T backend python -m app.trading.cli "$@"
status=$?
[ $status -ne 0 ] && echo "[$(date -Iseconds)] trading $* exited with $status"
exit $status
