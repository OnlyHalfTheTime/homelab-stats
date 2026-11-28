# public.json schema

Published at <https://raw.githubusercontent.com/OnlyHalfTheTime/homelab-stats/data/public.json>, schema `1`. Treat every value as untrusted input: render with `textContent` / d3 `.text()` only.

```
{ "schema": 1, "generated": "2026-11-28T12:05-05:00", "sections": { <name>: { "as_of": ISO-minutes, ... } } }
```

Every section has `as_of`. A section can be missing (source never configured or never succeeded) or stale (source failing, so it's carried forward from an earlier run). Flag stale data after 12h. Counts are integers. Byte values are bytes. Durations ending `_s` are seconds. Dates are `YYYY-MM-DD` in America/New_York. Daily series cover whole days only, oldest first, at most 30 entries, and can be empty.

## Existing sections (page already uses these)

| Section | Fields |
|---|---|
| `storage` | `pools`, `all_healthy` (bool/null), `total {size, used}`, `media {size, used}`, `media_used_daily [{date, used}]` (≤365) |
| `drives` | `count`, `hdd`, `ssd`, `raw_bytes`, `replaced` |
| `backups` | `ok`, `jobs`, `last_success` (ISO or null) |
| `smart` | `tracked`, `passing`, `failing`, `power_on_hours` |
| `dns` | `resolvers`, `last24h {total, blocked}`, `blocklist_domains`, `daily [{date, total, blocked}]` |
| `wan` | `daily [{date, rx, tx}]` (bytes). `as_of` = last hourly sample |

## New sections (added 2026-11-28)

| Section | Fields | Notes |
|---|---|---|
| `router` | `uptime_s` | Router uptime at `as_of` (last hourly sample). Current uptime ≈ `uptime_s + (now - as_of)`. |
| `nas` | `uptime_s`, `apps`, `apps_running`, `vms`, `vms_running`, `snapshots`, `last_scrub` (ISO or null), `scrub_errors` | `last_scrub` is the *oldest* of the pools' latest scrubs. |
| `services` | `monitors`, `up`, `availability_30d` (percent, 2 dp, or null), `daily [{date, availability}]` | From Uptime Kuma, sampled hourly. Pending/maintenance monitors are excluded from availability. Null until the first whole day. |
| `speed` | `latest {down_mbps, up_mbps, ping_ms}`, `daily [{date, down_mbps, up_mbps, ping_ms}]` | One Ookla test a night, ~03:20–03:50. `as_of` = when it ran. |
| `plex` | `library {movies, shows, episodes, artists, albums, tracks}`, `all_time {since, plays, watched_s}`, `last30 {plays, watched_s, viewers, streams {direct_play, direct_stream, transcode}}`, `daily [{date, plays, watched_s, movies, tv, music}]` | From Tautulli. `since` = first play in history (date). `viewers` = distinct people who played something in 30 days. `daily` movies/tv/music are play counts. |

## Example (abridged, real values from 2026-11-28)

```json
"router":   {"as_of": "...", "uptime_s": 1300283},
"nas":      {"as_of": "...", "uptime_s": 1034101, "apps": 2, "apps_running": 2, "vms": 6, "vms_running": 4,
             "snapshots": 86, "last_scrub": "2026-11-17T00:23-05:00", "scrub_errors": 0},
"services": {"as_of": "...", "monitors": 14, "up": 14, "availability_30d": 99.87, "daily": [{"date": "2026-11-29", "availability": 100.0}]},
"speed":    {"as_of": "...", "latest": {"down_mbps": 936.0, "up_mbps": 36.0, "ping_ms": 9.9}, "daily": [...]},
"plex":     {"as_of": "...", "library": {"movies": 702, "shows": 256, "episodes": 13029, "artists": 66, "albums": 222, "tracks": 2852},
             "all_time": {"since": "2019-01-02", "plays": 34447, "watched_s": 67959230},
             "last30": {"plays": 489, "watched_s": 879955, "viewers": 20,
                        "streams": {"direct_play": 298, "direct_stream": 2, "transcode": 178}},
             "daily": [{"date": "2026-11-27", "plays": 20, "watched_s": 42696, "movies": 6, "tv": 14, "music": 0}]}
```

(`services` and `speed` example values are illustrative: Kuma needs its API key, and the speed test hasn't run on claudesrv yet.)
