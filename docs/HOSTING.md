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

## Moving between servers

Only one machine may run the trading jobs and IB Gateway at a time (IBKR allows one session per
username, and two cron schedules would submit orders twice).

1. Old server: `crontab -r`, `docker compose --profile ibkr stop backend ib-gateway`.
2. Copy the `stock_platform_db_data` volume (database, simulated broker state) and `.env`.
   Don't copy `stock_platform_ib_settings`: a fresh volume makes the gateway do a clean login.
3. New server: deploy, `trading.sh check`, `trading.sh reconcile`, `install-cron.sh`.
4. Switch DNS / the tunnel hostnames. Then `docker compose down` on the old server.

## Keeping IB Gateway logged in

- Nightly restart at 23:59 New York reuses the session (no login).
- IBKR requires a full logout once a week; `TWS_COLD_RESTART` (`IB_COLD_RESTART`, default `07:05`
  New York) does a fresh login every Sunday. Live accounts get a 2FA push at that time.
- `scripts/gateway-watchdog.sh` (cron, every 15 min) restarts the gateway after two failed API pings,
  at most once per 2 hours, and notifies via `NOTIFY_URL`. Set `NOTIFY_URL`: without it, failures
  only show in the admin page events.
