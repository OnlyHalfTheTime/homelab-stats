# CLAUDE.md: homelab-stats

Context for Claude Code sessions working on this repo. Ported from a claude.ai chat on 2026-11-27.

## What this is
A public stats page for Daniel's homelab at https://dansagner.com/stats/, for his Plex buddies. Just for fun: data changes slowly, so freshness every 4h is plenty.

- **This repo** (public): `collector/` (the script + systemd units) on `main`. The collector pushes `public.json` to the root of the orphan **`data` branch** so its ~6 commits/day stay out of `main`.
- **Site repo**: `OnlyHalfTheTime/dansagner`, local checkout `~/hugo/dansagner-claude` on the laptop (tufmachine). Hugo, custom layouts, no theme. GitHub Actions deploys to Pages on every push to `main`. The page fetches `https://raw.githubusercontent.com/OnlyHalfTheTime/homelab-stats/data/public.json` in the browser, so the site never rebuilds for stats.
- No live Claude dashboard (decided against: not worth it).

## Status (2026-11-27)
- [x] Collector written and tested against fake API responses only (never run against the real APIs).
- [x] Pushed here.
- [x] **Site files committed and pushed 2026-11-28** (previously uncommitted in `~/hugo/dansagner-claude`). Files: `content/stats/`, `layouts/_shortcodes/homelab-stats.html`, `static/js/stats.js`, `static/js/d3.stats.min.js`, `static/js/LICENSE-d3.txt`, `assets/css/stats.css`. That repo also has unrelated uncommitted work in `content/projects/`. Commit only what's asked.
- [x] Installed on claudesrv 2026-11-28; first real publish OK. Daniel has no sudo on claudesrv: he runs root steps via `su -`.
- [x] Page live at /stats/ (site commit pushed 2026-11-28).
- [ ] Extra sources (router uptime, TrueNAS extras, Kuma, speed test, Tautulli) written and tested live read-only from the agent; Kuma and speed test only against fakes. Install per README "Extra sources". Page tiles/charts for them: laptop session, spec in `docs/public-json.md`.
- [x] Site: JSON URL (in the shortcode's default) points at the `data` branch.
- [ ] Nav link to /stats/ (one `[[menus.main]]` entry in `hugo.toml`). Daniel hasn't decided.

## Architecture (decided, don't change without asking)
- The collector runs on **claudesrv** (Debian 13 VM, 192.168.73.121) as a dedicated **`stats` system user**, NOT as `claude-agent`. That way the Claude agent never holds this repo's deploy key.
  - **Sudo steps are Daniel's to run.** If `claude-agent` has sudo, reading the key would defeat the separation. The agent can help with everything that doesn't need root or the `stats` user's files.
- Paths:
  - code: `/opt/homelab-stats/homelab_stats.py` (installed copy; a push here never runs new code on claudesrv by itself)
  - config: `/etc/homelab-stats/env` (root 0600, loaded by systemd)
  - state and data checkout: `/var/lib/homelab-stats/`
  - keys: `/home/stats/.ssh/`
- Timers:
  - `homelab-stats-sample`: hourly, reads MikroTik WAN counters + uptime and Uptime Kuma monitor states.
  - `homelab-stats-speedtest`: nightly ~03:20-03:50.
  - `homelab-stats-publish`: 00/04/08/12/16/20 at :05, collects everything and pushes. The 00:05 run also records yesterday's DNS totals.
- Deps: stdlib + `python3-websocket`.

## Public data rule
Aggregate numbers only. Never publish hostnames, IPs, pool or dataset names, serials, versions, usernames, per-service or per-client detail, or hourly traffic (it would show when the house is empty). The collector builds every output field from numbers it computed; no string from an API is copied through. Keep it that way.

## Sources (all on the LAN, read-only creds the audit already uses)
| Source | Access | Used for |
|---|---|---|
| MikroTik hEX S 192.168.73.1 | SSH as `collector` (read+ssh, pinned to .121). WAN iface `EtherWAN1` | daily rx/tx totals |
| TrueNAS SCALE 25.10.6 (Nastalgia) 192.168.73.98 | API key, user `audit`, read-only admin | pools (size/allocated/healthy), disks, replication + rsync task state |
| Scrutiny 192.168.73.98:31054 | none | drives passing SMART, total power-on hours |
| Pi-hole v6 ×2 (.200 Docker, .2 Pi) | app passwords (full admin; v6 has no read-only role) | 24h total/blocked, blocklist size |
| Plex .203 | no token | not used directly; Tautulli instead |
| Tautulli 192.168.73.200:8181 | API key (full Tautulli admin) | library counts, all-time/30-day plays + hours, daily plays, stream types, distinct viewers |
| Uptime Kuma 192.168.73.200:3001 | API key (only grants `/metrics`) | monitors up, hourly-sampled availability |
| Ookla speedtest CLI on claudesrv | none | nightly down/up/ping |

The agent's own creds are in `~claude-agent/.truenas.env`, `~/.pihole.env`, `~/.tautulli.env`, `~/.ssh/mikrotik_audit`. No Kuma key for the agent. The `stats` user gets copies; env var names in `collector/env.example`.

## Gotchas
- TrueNAS: JSON-RPC over `wss://<host>/api/current` with `auth.login_ex` / `API_KEY_PLAIN`. REST is deprecated and removed in TrueNAS 26. **Never use `ws://`/http: TrueNAS revokes an API key sent over plain HTTP.** Self-signed cert: `TRUENAS_VERIFY_TLS=0`.
- Pi-hole v6 has a small session pool; the collector logs out (`DELETE /api/auth`) after every read.
- Router counters reset on reboot; that hour counts bytes since boot.
- Each WAN interval counts toward the date of the sample that *started* it (00:00 sample -> yesterday). WAN `as_of` = last sample time, not publish time.
- The `pool.query` fields (`size`, `allocated`) and the `rsynctask.query` job fields are written from docs and memory, not checked against the live system. Verify with the step 6 dry run.
- Daniel's `~/audit` on claudesrv is maintained by the agent itself. Don't edit it from here, and keep this collector separate from it.

## Site page notes
- Shortcode `{{< homelab-stats >}}`; JSON URL override via `src=` or `params.homelabStatsJSON`.
- `stats.js` writes data with `textContent` / d3 `.text()` only (the JSON is untrusted input).
- Series colors: blue `#338ced`, orange `#e76624`, validated for colorblind safety on the site's dark surface.
- The d3 bundle is a custom ~80 KB esbuild subset (selection, scale, axis, shape, array, format, time, time-format). Rebuild if a chart needs another module.
- `public.json` field reference: `docs/public-json.md`.
- Stale banner after 12h. Charts hide until there's enough data: WAN/DNS ≥2 days, storage growth ≥7 days.

## Daniel's preferences
Direct and brief, no flattery, push back when he's wrong. Systems admin, comfortable with depth. Shorthand: GA = go ahead, s10y = successfully, tmr = tomorrow. Site prose in his voice, no profanity.
