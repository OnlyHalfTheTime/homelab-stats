# homelab-stats

Public, aggregate-only numbers from Daniel's homelab, drawn at <https://dansagner.com/stats/>.

- `public.json` on the **`data` branch** (not `main`): written by the collector every 4 hours, so its commits stay out of `main`'s history. Page URL: <https://raw.githubusercontent.com/OnlyHalfTheTime/homelab-stats/data/public.json>. Totals only: no hostnames, IPs, pool or dataset names, serials, versions or per-service detail.
- `collector/`: the script that writes it. Runs on claudesrv as the `stats` user.

| Timer | When | Does |
|---|---|---|
| `homelab-stats-sample` | hourly | Reads the MikroTik WAN byte counters and uptime, and Uptime Kuma's monitor states, into local state (`/var/lib/homelab-stats/state.json`). Each WAN hour counts toward the day it started on. |
| `homelab-stats-speedtest` | 03:20–03:50 | One Ookla speed test (about 1 GB, which also shows in that day's WAN total) |
| `homelab-stats-publish` | 00:05, 04:05, … 20:05 | Collects TrueNAS, Scrutiny, Pi-hole and Tautulli numbers, builds `public.json`, commits, pushes |

Field-by-field description of `public.json`: [docs/public-json.md](docs/public-json.md).

If a source fails, its section is carried forward from the last run and keeps its old `as_of`. WAN's `as_of` is the last hourly sample, so a dead sampler shows as stale too. The page flags data older than 12 hours as stale.

Daily WAN totals start after the first full day of hourly samples; the daily DNS series fills one day at a time from the 00:05 run.

## Install on claudesrv

Run as a sudo-capable user. The `stats` user is separate from `claude-agent` so the agent never holds this repo's deploy key.

The `collector/...` paths below are relative to a checkout of this repo. `~claude-agent` is mode 700, so use your own clone, not the agent's:

```bash
# 0. your own checkout; run everything below from it
git clone https://github.com/OnlyHalfTheTime/homelab-stats.git ~/homelab-stats
cd ~/homelab-stats

# 1. user, packages, code
sudo apt install -y python3-websocket git jq
sudo useradd --system --create-home --home-dir /home/stats --shell /usr/sbin/nologin stats
sudo install -d -o stats -g stats -m 700 /home/stats/.ssh
sudo install -d -m 755 /opt/homelab-stats
sudo install -m 644 collector/homelab_stats.py /opt/homelab-stats/

# 2. router key + known_hosts (router entry copied from the agent; GitHub's from its published keys)
sudo install -o stats -g stats -m 600 ~claude-agent/.ssh/mikrotik_audit /home/stats/.ssh/mikrotik
{ sudo ssh-keygen -F 192.168.73.1 -f ~claude-agent/.ssh/known_hosts | grep -v '^#'
  curl -fsS https://api.github.com/meta | jq -r '.ssh_keys[] | "github.com " + .'
} | sudo install -o stats -g stats -m 644 /dev/stdin /home/stats/.ssh/known_hosts

# 3. deploy key: add the .pub to github.com/OnlyHalfTheTime/homelab-stats
#    Settings > Deploy keys > Add, tick "Allow write access"
sudo -u stats ssh-keygen -t ed25519 -N '' -C stats@claudesrv -f /home/stats/.ssh/homelab-stats-deploy
sudo cat /home/stats/.ssh/homelab-stats-deploy.pub

# 4. config: fill in values from ~claude-agent/.truenas.env and ~claude-agent/.pihole.env.
#    The names differ, so don't paste lines as-is:
#      .truenas.env  TRUENAS_KEY     -> TRUENAS_API_KEY
#      .pihole.env   PIHOLEn_URL     -> PIHOLEn_URL (same)
#      .pihole.env   PIHOLEn_PASS    -> PIHOLEn_PASSWORD
#    Single quotes around values are fine (systemd strips them).
#    sudo cat ~claude-agent/.truenas.env ~claude-agent/.pihole.env
sudo install -d -m 700 /etc/homelab-stats
sudo install -m 600 collector/env.example /etc/homelab-stats/env
sudoedit /etc/homelab-stats/env

# 5. data-branch checkout the publisher pushes from (needs the step 3 deploy key added on GitHub first)
sudo install -d -o stats -g stats -m 700 /var/lib/homelab-stats
sudo -u stats env GIT_SSH_COMMAND="ssh -i /home/stats/.ssh/homelab-stats-deploy -o IdentitiesOnly=yes" \
  git clone --branch data --single-branch git@github.com:OnlyHalfTheTime/homelab-stats.git /var/lib/homelab-stats/repo

# 6. dry run: prints the JSON, pushes nothing
sudo systemd-run --pty --wait --collect --uid=stats --gid=stats \
  -p EnvironmentFile=/etc/homelab-stats/env -p StateDirectory=homelab-stats \
  /usr/bin/python3 /opt/homelab-stats/homelab_stats.py publish --dry-run

# 7. timers
sudo install -m 644 collector/systemd/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now homelab-stats-sample.timer homelab-stats-publish.timer
sudo systemctl start homelab-stats-sample.service homelab-stats-publish.service
journalctl -u 'homelab-stats-*' -n 50
```

`DRIVES_REPLACED` in the env file is set by hand; bump it when a drive dies.

### Extra sources (added 2026-11-28)

On an existing install, as root, from an up-to-date checkout:

```bash
# Ookla speedtest CLI (static binary; sha256 as downloaded 2026-11-28)
curl -fsSLo /tmp/ookla.tgz https://install.speedtest.net/app/cli/ookla-speedtest-1.2.0-linux-x86_64.tgz
echo "5690596c54ff9bed63fa3732f818a05dbc2db19ad36ed68f21ca5f64d5cfeeb7  /tmp/ookla.tgz" | sha256sum -c
tar -xzf /tmp/ookla.tgz -C /opt/homelab-stats speedtest && chown root:root /opt/homelab-stats/speedtest && chmod 755 /opt/homelab-stats/speedtest

# new code and units
install -m 644 collector/homelab_stats.py /opt/homelab-stats/
install -m 644 collector/systemd/* /etc/systemd/system/
systemctl daemon-reload

# config: add the TAUTULLI_*, KUMA_* and SPEEDTEST_BIN lines from collector/env.example
#   Tautulli key: copy from ~claude-agent/.tautulli.env (TAUTULLI_API_KEY, same name)
#   Kuma key: Kuma > Settings > API Keys > Generate (it only grants /metrics)
nano /etc/homelab-stats/env

# try each by hand, then enable the speed test timer
systemctl start homelab-stats-sample.service homelab-stats-speedtest.service
journalctl -u homelab-stats-sample -u homelab-stats-speedtest -n 20
systemctl enable --now homelab-stats-speedtest.timer
systemd-run --pty --wait --collect --uid=stats --gid=stats \
  -p EnvironmentFile=/etc/homelab-stats/env -p StateDirectory=homelab-stats \
  /usr/bin/python3 /opt/homelab-stats/homelab_stats.py publish --dry-run
```

## Updating the collector

The timers run `/opt/homelab-stats/homelab_stats.py`, not the git checkout, so a push to this repo never runs new code on claudesrv by itself. After changing it: `git pull` somewhere on claudesrv, then `sudo install -m 644 collector/homelab_stats.py /opt/homelab-stats/`.

## Notes

- TrueNAS: JSON-RPC over `wss://…/api/current` (REST is gone in TrueNAS 26). Never point it at `ws://`: TrueNAS revokes an API key sent over plain HTTP.
- Pi-hole v6 has no read-only role, so the app passwords are full admin. The collector only reads `/api/stats/summary` and logs out every time (v6 has a small session pool).
- WAN counters reset when the router reboots; that hour counts bytes since boot.
- Tautulli's API key is full Tautulli admin (LAN only, root-only env file), same trade-off as the Pi-hole passwords. Only counts and totals are published: no titles, usernames, now-playing or hour-of-day data.
- The speed test result includes ISP, server and external IP; the collector keeps only the three numbers.
