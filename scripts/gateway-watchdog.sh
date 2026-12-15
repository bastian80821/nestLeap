#!/usr/bin/env bash
# IB Gateway session manager (cron, every 15 min; the name is kept for the external monitor).
#
# The gateway is OFF unless NestLeap needs IBKR. `cli gateway-wanted` decides (see
# execution.gateway_plan) and answers:
#   login <why>  there's IBKR work and it's inside your login window (TRADING_LOGIN_WINDOW in
#                TRADING_USER_TZ, default 19:00-23:00 Sydney) before the trading day: log in
#   keep <why>   a session for today's work: keep a running gateway, but don't log in now
#   no <why>     nothing to do: log out
# A login on a live account sends ONE IBKR Mobile push, announced first (login_needed). The
# session then lasts through the trading day and ends after the 22:00 UTC reconcile. So at most
# one login per trading week, in your evening, none in weeks without trades, none after reboots.
#
# Limits: a missed push is not retried by the gateway itself (TWOFA_TIMEOUT_ACTION=exit). This
# script tries again after 30 minutes, at most 3 logins a day, only inside the login window
# (or any time with `trading.sh session <minutes>`).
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
send() {  # kind level title message. Sent by the backend container, where NOTIFY_URL (e.g.
          # host.docker.internal) resolves; a failed delivery is logged, never silent.
  local out
  if ! out=$(docker compose exec -T backend python -m app.trading.cli notify --kind "$1" --level "$2" \
             --title "$3" "$4" 2>&1); then
    log "NOTIFY FAILED ($1): $(echo "$out" | grep -E "failed|not delivered|Error" | tail -1)"
    return 1
  fi
}
gw() { docker compose --profile ibkr "$@"; }

answer=$(docker compose exec -T backend python -m app.trading.cli gateway-wanted 2>/dev/null | tail -1)
if [ -z "$answer" ]; then log "backend not answering"; exit 1; fi
word=${answer%% *}; why=${answer#* }
running=$(gw ps -q --status running ib-gateway 2>/dev/null)
now=$(date +%s); today=$(date -u +%F)
[ -f "$STATE.attempts" ] && read -r a_day a_count a_last a_gaveup < "$STATE.attempts"
[ "${a_day:-}" = "$today" ] || { a_count=0; a_last=0; a_gaveup=0; }
save() { echo "$today $a_count $a_last $a_gaveup" > "$STATE.attempts"; }

if [ "$word" != login ] && [ "$word" != keep ]; then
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
if [ "$word" != login ]; then
  log "outside your login window: not logging in ($why)"
  exit 0
fi
if [ "$a_count" -ge $MAX_ATTEMPTS ]; then
  if [ "$a_gaveup" != 1 ]; then
    a_gaveup=1; save
    send login_failed error "IBKR login failed" "IBKR login failed $MAX_ATTEMPTS times today (push not approved?). Trading waits for your next login window. To log in now: ./scripts/trading.sh session 60, then approve the IBKR Mobile push."
    log "gave up for today after $MAX_ATTEMPTS login attempts ($why)"
  fi
  exit 1
fi
if [ $((now - a_last)) -lt $RETRY_AFTER ]; then exit 0; fi

a_count=$((a_count + 1)); a_last=$now; save
send login_needed warning "IBKR login" "NestLeap is logging in to IBKR now ($why). Approve the IBKR Mobile push in the next few minutes. Login $a_count of $MAX_ATTEMPTS today."
log "starting gateway, login attempt $a_count ($why)"
gw up -d ib-gateway >/dev/null 2>&1
