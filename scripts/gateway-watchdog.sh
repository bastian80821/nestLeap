#!/usr/bin/env bash
# Restarts IB Gateway when its API stops answering (two failed pings in a row), at most
# once every 2 hours, and sends a notification. Cron: every 15 minutes.
# A restart is a fresh login: on a live account that means a 2FA push to your phone.
set -uo pipefail
cd "$(dirname "$0")/.."
STATE=/var/tmp/nestleap-gateway-watchdog
fails=$(cat "$STATE.fails" 2>/dev/null || echo 0)
last=$(cat "$STATE.restarted" 2>/dev/null || echo 0)
now=$(date +%s)

grep -q '^TRADING_BROKER=ibkr' .env 2>/dev/null || exit 0
if docker compose exec -T backend python -m app.trading.cli ping >/dev/null 2>&1; then
  echo 0 > "$STATE.fails"
  exit 0
fi
fails=$((fails + 1)); echo "$fails" > "$STATE.fails"
echo "[$(date -u +%FT%TZ)] gateway ping failed ($fails in a row)"
[ "$fails" -ge 2 ] || exit 0

notify_url=$(grep '^NOTIFY_URL=' .env | cut -d= -f2-)
send() { [ -n "$notify_url" ] && curl -fsS -m 10 -H "Title: NestLeap: IB Gateway" -H "Priority: high" -d "$1" "$notify_url" >/dev/null || true; }

if [ $((now - last)) -lt 7200 ]; then
  [ "$fails" -eq 4 ] && send "IB Gateway still not answering after a restart. Trading is paused; check docker compose logs ib-gateway."
  exit 1
fi
echo "[$(date -u +%FT%TZ)] restarting ib-gateway"
docker compose restart ib-gateway >/dev/null 2>&1
echo "$now" > "$STATE.restarted"
send "IB Gateway stopped answering and was restarted (fresh login). Live accounts: approve the 2FA push."
