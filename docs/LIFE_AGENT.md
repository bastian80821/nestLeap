# life-agent ↔ NestLeap: trading updates and approvals in Telegram

Handoff for the life-agent session. NestLeap (another session maintains it) now offers a scoped key,
a chat summary and structured push notifications. Your part is the receiving end in life-agent: push
messages into Telegram, Approve/Reject buttons for proposed weeks, and a `/nestleap` command.

## Context

- NestLeap trades a **real** IBKR account (live since 7 Dec 2026, account ending 2844), with
  **manual approval**. Every Sunday 02:00 UTC the batch proposes up to 2 whole-share buys (max EUR 400
  new money) plus any sells. Nothing is sent to IBKR until the week is approved. Approved orders go out
  from 15:00 UTC on the next trading day; unfilled ones are cancelled at 19:45 UTC.
- Approving can only release the orders the strategy proposed (the caps are enforced again at
  submission). It can't create or change orders.
- NestLeap runs on the same box: `~/stock_platform` (user `bastian`), Docker Compose. Caddy listens on
  `127.0.0.1:80` and routes by Host header.

## What NestLeap provides

**Key.** `TRADING_AGENT_KEY` in `~/stock_platform/.env`, already generated (64 hex chars, never shown).
Send it as header `X-Admin-Key`. It is accepted only by these endpoints. Everything else needs the
admin key and returns 403:

| Endpoint | Use |
|---|---|
| `GET /api/admin/trading/summary` | Short plain-text state for chat, plus fields (below) |
| `GET /api/admin/trading` | Full JSON state: run, orders, pool, last audit with all checks, last 25 events |
| `POST /api/admin/trading/runs/{id}/approve` | Approve a proposed week → `{"run_id", "status": "approved"}` |
| `POST /api/admin/trading/runs/{id}/reject` | Reject it → `{"status": "rejected"}` |
| `POST /api/admin/trading/kill?on=true&reason=...` | Halt all trading. `on=false` (resume) is refused for this key: the user resumes in the admin page |

Approve/reject return **409** with a reason when the run isn't awaiting approval (already decided,
expired, or a newer run exists). Approvals are logged as "by life-agent" in NestLeap's tamper-evident
audit log.

**Base URL from the host:** `http://127.0.0.1` with header `Host: nestleap.au`. That's local, and works
even when Cloudflare or the internet is down. Check it with
`curl -s -H 'Host: nestleap.au' http://127.0.0.1/api/health`.

**Summary response:**
```json
{
  "text": "NestLeap LIVE · pool EUR 184 · proceeds $0\nRun 4 · week of 2026-12-06 · APPROVED\nRISK-OFF: S&P 500 below its 200-day average, holding 30% cash\nBudget $200 · new money drawn EUR 0 of 184\n• BUY 1 CTSH ~$66 — +19% upside to fair value, score 84\n• BUY 1 NFLX ~$58 — +41% upside to fair value, score 82\nLast audit 2026-12-11: passed",
  "mode": "live", "kill_switch": false, "kill_reason": null,
  "run_id": 4, "run_status": "approved", "awaiting_approval": false, "risk_off": true,
  "orders": [{"id": 6, "side": "buy", "ticker": "CTSH", "quantity": 1.0, "est_value": 66.02, "status": "approved"}]
}
```
Order lines get a state tag once they move: `[submitted, limit $66.35]`, `[filled 1 @ $65.80, fee $0.35]`,
`[blocked: <reason>]`, `[cancelled]`. Errors from the last 24 h are appended as `Problem ...` lines. The
text is meant to be sent as is.

**Push notifications.** NestLeap POSTs each important event to `NOTIFY_URL`:
- body: plain-text message
- headers: `Title` (e.g. `NestLeap: proposed`), `Priority` (`high` for errors), `X-NestLeap-Kind`,
  `X-NestLeap-Level` (`info|warning|error`), `X-NestLeap-Mode` (`live|paper`), `X-NestLeap-Run` (run id,
  on run events), and `Authorization: Bearer <NOTIFY_TOKEN>`.
- timeout 10 s. Failures are logged and ignored, so the receiver should answer fast (queue, then send).

Kinds you'll see:

| Kind | When | Suggested handling |
|---|---|---|
| `proposed` | Sunday ~02:45 UTC (catch-up Monday 13:00) | If `X-NestLeap-Run` is set and the summary says `awaiting_approval` for that run: send the summary text with **Approve** / **Reject** buttons |
| `approved` / `rejected` | after a decision | short confirmation |
| `submitted` | orders sent (warning if some were blocked by the live price check) | forward |
| `week_done` | all orders of the run filled/cancelled | forward with the summary |
| `expired` | approved run not sent within 6 days | forward |
| `pool_low` | pool money nearly used up | forward (the user deposits and records it) |
| `kill_switch` | trading halted or resumed | forward, high priority when ON |
| `login_needed` | NestLeap is logging in to IBKR now (in the user's evening login window, 19:00-23:00 Sydney, before the trading day after an approval) | forward **immediately**, high priority: the user approves the IBKR Mobile push that follows within a few minutes. A push without this message first is not from NestLeap |
| `login_failed` | 3 logins today weren't approved; trading waits for the next trading day | forward, high priority |
| level `error` (e.g. `order_failed`, `fx_failed`, `sync_failed`, `propose_error`, `submit_error`) | failures | forward, high priority |
| `fx`, `baseline`, `archived`, audit results | informational | forward or batch into the brief |

## What to build in life-agent

1. **Receiver** at a local path, e.g. `http://<host>:<port>/nestleap`. NestLeap's backend reaches the
   host as `host.docker.internal` (mapped to the Docker bridge gateway), so the listener must accept
   connections from the Docker bridge (bind `0.0.0.0` or the bridge IP, check any firewall). Reject
   requests without the right `Authorization: Bearer` token. Test from inside NestLeap's container:
   `cd ~/stock_platform && docker compose exec -T backend curl -s -o /dev/null -w '%{http_code}' -X POST http://host.docker.internal:<port>/nestleap`.
2. **Approve/Reject buttons** for `proposed` in live mode:
   - Only the user's own Telegram account may press them.
   - On press, fetch the summary first, and act only if `run_id` matches and `awaiting_approval` is
     true. Otherwise tell the user why (already decided, expired, newer run).
   - Then POST approve/reject and edit the message with the result. On 409, show NestLeap's reason.
   - Never approve automatically, without a press.
3. **`/nestleap` command**: send the summary text.
4. Optional: a **Halt trading** button (`kill?on=true`) on error messages.
5. Don't double-alert: your existing NestLeap monitor checks state (containers, logs, kill switch).
   These pushes are events. If both fire for the same failure, prefer one message.
6. **Morning brief**: a line from the summary (run status, risk-off, fills) next to your Flex-based
   portfolio section. If the two views ever disagree (positions or cash), say so: NestLeap's records
   and IBKR's statement should always match.

## Setup on the box (no secrets shown)

The keys already exist in NestLeap's `.env`: `TRADING_AGENT_KEY` and `NOTIFY_TOKEN`. Copy them to
life-agent's env with sudo, without printing, for example:
```bash
grep -E '^(TRADING_AGENT_KEY|NOTIFY_TOKEN)=' ~/stock_platform/.env | sed 's/^/NESTLEAP_/' | sudo tee -a /opt/life-agent/.env >/dev/null
```
Once the receiver works, set NestLeap's `NOTIFY_URL` and restart only NestLeap's backend:
```bash
cd ~/stock_platform && sed -i '/^NOTIFY_URL=/d' .env && echo 'NOTIFY_URL=http://host.docker.internal:<port>/nestleap' >> .env && docker compose up -d backend
```
Changing `NOTIFY_URL` is the only NestLeap change for you to make. Don't edit NestLeap's code or other
`.env` values, and don't run trading commands. Describe any other need to the user, for the NestLeap session.

**Your existing monitor** depends on NestLeap log formats (see `docs/HOSTING.md`). None of them changed.
**Changed 11 Dec 2026 (weekly IBKR session):** IB Gateway is now **off** most of the time and logs in
only around a trading day with approved orders (see `docs/HOSTING.md`, "IBKR login"). For your monitor:
- `ib-gateway` being stopped is normal. Alert only if the summary's `ibkr_session.wanted` is true and
  the gateway still isn't answering (or on `login_failed`).
- On days without trading, `trading.sh reconcile` prints `reconcile skipped: IBKR logged out (...)` and
  exits 0 instead of `reconciled`. Don't alert on a missing `reconciled` line for those days.
- The watchdog log now says `starting gateway, login attempt N`, `logging in, waiting for the IBKR Mobile
  approval`, `gateway stopped, IBKR logged out`, `outside your login window: not logging in`, and
  `NOTIFY FAILED (<kind>): ...` if a push couldn't be delivered. The fails file counts failed
  logins today while a session is wanted (0 otherwise).
- The summary has a new line: `IBKR: logged out · next login <time> Sydney time`, `IBKR: login window
  now, approve the IBKR Mobile push`, or `IBKR: session for today (...)`. Field `ibkr_session`:
  `wanted`, `login` (inside the login window now), `reason`, `next_login`.
- **15 Dec 2026:** logins moved from 30 min before the US open (01:00 Sydney) to the user's evening
  window, and the watchdog's messages now go through NestLeap's backend container, so they no longer
  depend on `host.docker.internal` resolving on the host.

**IBKR Flex.** NestLeap's monthly statement audit needs its own Flex query (Activity, XML, sections
*Trades* with *Order Reference*, and *Cash Transactions*). It can use the same Flex token as yours. That's
for the user and the NestLeap session to set up, not you.
