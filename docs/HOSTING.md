# Hosting

NestLeap runs as one Docker Compose stack (backend, frontend, Caddy, optionally IB Gateway and
Cloudflare Tunnel) on any Linux box with Docker. Checkout at `~/stock_platform` (the folder name
fixes the Docker volume names: `stock_platform_db_data`, `stock_platform_ib_settings`).

## Behind a home router: Cloudflare Tunnel

No open ports and no static IP needed. Cloudflare terminates HTTPS and forwards to `http://caddy:80`.

1. Cloudflare (free plan): add the site `nestleap.au`, then change the nameservers at the registrar
   to the two Cloudflare shows.
2. Zero Trust → Networks → Tunnels → Create a tunnel (Cloudflared), name `nestleap`, environment
   Docker. Copy the token (the long string after `--token`).
3. Public hostnames on the tunnel: `nestleap.au` → `HTTP` `caddy:80`, and the same for `www.nestleap.au`
   (delete the old A records for those names first).
4. `.env` on the server:
   ```
   CLOUDFLARE_TUNNEL_TOKEN=<token>
   SITE_ADDRESS=http://nestleap.au, http://www.nestleap.au
   ```
5. `./scripts/deploy.sh` (adds the `tunnel` profile when the token is set).

Without a tunnel (public IP, ports 80/443 open), leave both unset and set `CADDY_BIND=0.0.0.0`:
Caddy then gets certificates itself. By default its ports are bound to localhost only.

## New server

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-v2 docker-buildx
sudo usermod -aG docker "$USER"        # log out and back in
git clone https://github.com/bastian80821/nestLeap.git ~/stock_platform
# copy .env and the database volume from the old server (see below), then:
cd ~/stock_platform && ./scripts/deploy.sh && ./scripts/install-cron.sh
```

`install-cron.sh` replaces the user's whole crontab: keep that user's crontab for NestLeap only.

## Current server

Since 7 Dec 2026: `ssh bastian@agentbox`, checkout `~/stock_platform`, behind the Cloudflare Tunnel
`nestleap`. Backups in `~/backups`, logs in `~/logs`. The Hetzner server is deleted.

An external monitor (`~/sites/monitor/nestleap-status.py`, outside this repo) alerts via the user's
assistant and depends on: the `trading.sh` log lines (`trading <cmd>`, `... exited with N`), the exact
`reconciled` line, the weekly/market/backup log markers, log names in `~/logs`, the cron times, the
five compose service names and healthchecks, `status` JSON `kill_switch`/`kill_reason`, and
`/var/tmp/nestleap-gateway-watchdog.fails`. Changing any of these needs the monitor updated too.
Since 11 Dec 2026 the `ib-gateway` container is stopped most of the time and `reconcile` prints
`reconcile skipped: IBKR logged out (...)` on days without trading (see below).

## Moving between servers

Only one machine may run the trading jobs and IB Gateway at a time (IBKR allows one session per
username, and two cron schedules would submit orders twice).

1. Old server: `crontab -r`, `docker compose --profile ibkr stop backend ib-gateway`.
2. Copy the `stock_platform_db_data` volume (database, simulated broker state) and `.env`.
   Don't copy `stock_platform_ib_settings`: a fresh volume makes the gateway do a clean login.
3. New server: deploy, `trading.sh check`, `trading.sh reconcile`, `install-cron.sh`.
4. Switch DNS / the tunnel hostnames. Then `docker compose down` on the old server.

## IBKR login: one session per trading week

IB Gateway is **off** unless NestLeap needs IBKR. Every gateway start is a fresh login, and on a
live account each login is an IBKR Mobile push, so the gateway never starts by itself:
no restart policy, `deploy.sh` doesn't start it, and a missed push isn't retried by the gateway
(`TWOFA_TIMEOUT_ACTION=exit`, `RELOGIN_AFTER_TWOFA_TIMEOUT=no`).

`scripts/gateway-watchdog.sh` (cron, every 15 min) asks the backend (`trading.sh gateway-wanted`:
`login`, `keep` or `no`, with the reason) and starts or stops the gateway:
- **Logs in:** only inside your login window, `TRADING_LOGIN_WINDOW` (local hours, default
  `19:00-23:00`) in `TRADING_USER_TZ` (default `Australia/Sydney`): the last window before the
  first trading day after you approve a week. For Sydney that's the evening before the US open
  (08:00-12:00 UTC). Times in messages are shown in that zone.
- **Stays logged in** through that trading day: submit, the 19:45 UTC cancel, the 22:00 UTC
  reconcile and audit (about 10-14 h, before IB Gateway's daily restart at 23:59 New York). Then
  it logs out.
- **Not logged in:** proposing (it works from NestLeap's own records, checked against IBKR at the
  end of every session), weeks without approved orders, nights, weekends, after reboots.
- Each login is announced first (`login_needed` via `NOTIFY_URL`). If the push isn't approved,
  it tries again after 30 min, at most 3 times a day, only inside the window, then sends
  `login_failed` and waits for the next window. The script sends its messages through the
  backend container (`trading.sh notify`), where `NOTIFY_URL` resolves, and logs
  `NOTIFY FAILED` if one isn't delivered.
- For a manual check: `./scripts/trading.sh session 30` (logs in within 15 min, any time of day),
  then `./scripts/trading.sh check`; `session 0` ends it early.

While IBKR is logged out, `submit`, `sync`, `reconcile` and `audit` print `<cmd> skipped: IBKR
logged out (...)` and exit 0. Only one machine may run the gateway (one session per username).
