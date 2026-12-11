#!/usr/bin/env bash
# IB Gateway session manager (cron, every 15 min; the name is kept for the external monitor).
#
# The gateway is OFF unless NestLeap needs IBKR. `cli gateway-wanted` decides: an approved week
# from 30 min before the market opens, open orders, or the check against the account after a
# trading day (see execution.gateway_plan). Then this script logs the gateway in, which on a live
# account sends ONE IBKR Mobile push, announced first via NOTIFY_URL, and stops it again when the
# work is done. So at most one login per trading week, at a time you know, none in weeks without
# trades, and none after reboots.
#
# Limits: a missed push is not retried by the gateway itself (TWOFA_TIMEOUT_ACTION=exit). This
# script tries again after 30 minutes, at most 3 logins a day, and never 21:00-06:00 UTC
# unless you asked for a session yourself (`trading.sh session <minutes>`).
#
# /var/tmp/nestleap-gateway-watchdog.fails (read by the external monitor): failed login
# attempts today while a session is wanted; 0 when the gateway answers or isn't needed.
set -uo pipefail
cd "$(dirname "$0")/.."
STATE=/var/tmp/nestleap-gateway-watchdog
MAX_ATTEMPTS=3
RETRY_AFTER=1800    # seconds between login attempts
LOGIN_GRACE=1200    # a started gateway gets this long to log in (2FA approval) before it counts as failed

grep -q '^TRADING_BROKER=ibkr' .env 2>/dev/null || exit 0
log() { echo "[$(date -u +%FT%TZ)] $*"; }
notify_url=$(grep '^NOTIFY_URL=' .env | cut -d= -f2-)
notify_token=$(grep '^NOTIFY_TOKEN=' .env | cut -d= -f2-)
mode=$(grep '^TRADING_MODE=' .env | cut -d= -f2-)
send() {  # kind level title message
  [ -n "$notify_url" ] || return 0
  local h=(-H "Title: NestLeap: $3" -H "X-NestLeap-Kind: $1" -H "X-NestLeap-Level: $2" -H "X-NestLeap-Mode: ${mode:-live}")
  [ "$2" = error ] && h+=(-H "Priority: high")
  [ -n "$notify_token" ] && h+=(-H "Authorization: Bearer $notify_token")
  curl -fsS -m 10 "${h[@]}" -d "$4" "$notify_url" >/dev/null || true
}
gw() { docker compose --profile ibkr "$@"; }

answer=$(docker compose exec -T backend python -m app.trading.cli gateway-wanted 2>/dev/null | tail -1)
if [ -z "$answer" ]; then log "backend not answering"; exit 1; fi
wanted=${answer%% *}; why=${answer#* }
running=$(gw ps -q --status running ib-gateway 2>/dev/null)
now=$(date +%s); today=$(date -u +%F)
[ -f "$STATE.attempts" ] && read -r a_day a_count a_last a_gaveup < "$STATE.attempts"
[ "${a_day:-}" = "$today" ] || { a_count=0; a_last=0; a_gaveup=0; }
save() { echo "$today $a_count $a_last $a_gaveup" > "$STATE.attempts"; }

if [ "$wanted" != yes ]; then
  echo 0 > "$STATE.fails"
  if [ -n "$running" ]; then
    gw stop ib-gateway >/dev/null 2>&1
    log "gateway stopped, IBKR logged out ($why)"
  fi
  exit 0
fi

if [ -n "$running" ]; then
  # Own client ID: the trading jobs use 17, and IBKR refuses a second connection with the same ID.
  if docker compose exec -T -e IB_CLIENT_ID="${WATCHDOG_CLIENT_ID:-18}" backend python -m app.trading.cli ping >/dev/null 2>&1; then
    echo 0 > "$STATE.fails"
    [ "$a_count" -gt 0 ] && { a_count=0; a_gaveup=0; save; log "logged in ($why)"; }
    exit 0
  fi
  started=$(date -d "$(docker inspect -f '{{.State.StartedAt}}' "$running")" +%s 2>/dev/null || echo 0)
  if [ $((now - started)) -lt $LOGIN_GRACE ]; then
    log "logging in, waiting for the IBKR Mobile approval ($why)"
    exit 0
  fi
  log "gateway not answering $(( (now - started) / 60 )) min after start: stopping it"
  gw stop ib-gateway >/dev/null 2>&1
fi

# A session is wanted and the gateway isn't logged in.
echo "$a_count" > "$STATE.fails"
hour=$((10#$(date -u +%H)))
if [[ "$why" != requested* ]] && { [ $hour -lt 6 ] || [ $hour -ge 21 ]; }; then
  log "night: not logging in ($why)"
  exit 0
fi
if [ "$a_count" -ge $MAX_ATTEMPTS ]; then
  if [ "$a_gaveup" != 1 ]; then
    a_gaveup=1; save
    send login_failed error "IBKR login failed" "IBKR login failed $MAX_ATTEMPTS times today (push not approved?). Trading waits: NestLeap tries again on the next trading day. To log in now: ./scripts/trading.sh session 60, then approve the IBKR Mobile push."
    log "gave up for today after $MAX_ATTEMPTS login attempts ($why)"
  fi
  exit 1
fi
if [ $((now - a_last)) -lt $RETRY_AFTER ]; then exit 0; fi

a_count=$((a_count + 1)); a_last=$now; save
send login_needed warning "IBKR login" "NestLeap is logging in to IBKR now ($why). Approve the IBKR Mobile push in the next few minutes. Login $a_count of $MAX_ATTEMPTS today."
log "starting gateway, login attempt $a_count ($why)"
gw up -d ib-gateway >/dev/null 2>&1
