#!/usr/bin/env python3
"""Homelab stats collector for dansagner.com/stats/.

Runs on claudesrv as the unprivileged `stats` user, from systemd timers:

  homelab_stats.py sample     hourly   router WAN counters + uptime, Uptime Kuma status -> local state
  homelab_stats.py speedtest  daily    one Ookla speed test -> local state
  homelab_stats.py publish    every 4h collect everything, write public.json, git push

Only aggregate numbers are published. Nothing read from an API is copied into the
output as a string: every published field is built here from numbers we computed,
dates we formatted, or labels defined in this file. No hostnames, IPs, pool names,
dataset names, serials, versions or per-service detail.

Config comes from the environment (systemd EnvironmentFile=/etc/homelab-stats/env).
Stdlib only, plus python3-websocket (websocket-client) for TrueNAS JSON-RPC.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import re
import datetime as dt
import json
import os
import ssl
import subprocess
import sys
import tempfile
import traceback
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA = 1
KEEP_DAYS = 400          # local history kept in state
PUBLISH_DAYS = 30        # daily series published for WAN and DNS
PUBLISH_STORAGE_DAYS = 365


# ---------------------------------------------------------------- config

def env(name: str, default: str | None = None, required: bool = False) -> str:
    v = os.environ.get(name, default)
    if required and not v:
        raise SystemExit(f"missing required env var {name}")
    return v or ""


TZ = ZoneInfo(env("STATS_TZ", "America/New_York"))
STATE_DIR = Path(env("STATE_DIRECTORY", "/var/lib/homelab-stats").split(":")[0])
STATE_FILE = STATE_DIR / "state.json"


def now() -> dt.datetime:
    return dt.datetime.now(TZ)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- state

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write(STATE_FILE, json.dumps(state, indent=1, sort_keys=True))


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.write("\n")
    os.replace(tmp, path)


@contextlib.contextmanager
def state_lock():
    """Sample, speedtest and publish all rewrite state.json; never let two overlap."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def last_days(series: dict, n: int = PUBLISH_DAYS, before: str | None = None) -> list[tuple[str, dict]]:
    return [(d, v) for d, v in sorted(series.items()) if before is None or d < before][-n:]


def prune_days(series: dict, keep: int = KEEP_DAYS) -> dict:
    cutoff = (now().date() - dt.timedelta(days=keep)).isoformat()
    return {d: v for d, v in series.items() if d >= cutoff}


# ---------------------------------------------------------------- MikroTik (WAN counters)

def routeros_seconds(v: str) -> int:
    """RouterOS uptime, e.g. '2w1d01:09:12' or '01:09:12', to seconds."""
    m = re.fullmatch(r"(?:(\d+)w)?(?:(\d+)d)?(\d+):(\d+):(\d+)", v.strip())
    if not m:
        raise ValueError(f"unexpected uptime {v!r}")
    w, d, hh, mm, ss = (int(x or 0) for x in m.groups())
    return (((w * 7 + d) * 24 + hh) * 60 + mm) * 60 + ss


def read_router() -> tuple[int, int, int]:
    """Return (rx_bytes, tx_bytes, uptime_s) via SSH as the read-only user."""
    iface = env("WAN_IFACE", "EtherWAN1")
    if not iface.replace("-", "").replace("_", "").isalnum():
        raise ValueError("WAN_IFACE has unexpected characters")
    cmd = [
        "ssh", "-i", env("ROUTER_SSH_KEY", required=True),
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=10",
        env("ROUTER_SSH", "collector@192.168.73.1"),
        f':put [/interface get [find name="{iface}"] rx-byte]; '
        f':put [/interface get [find name="{iface}"] tx-byte]; '
        ':put [/system resource get uptime]',
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True).stdout
    lines = [x.strip() for x in out.replace("\r", "").splitlines() if x.strip()]
    if len(lines) != 3 or not (lines[0].isdigit() and lines[1].isdigit()):
        raise ValueError(f"unexpected router output: {out!r}")
    return int(lines[0]), int(lines[1]), routeros_seconds(lines[2])


def sample_wan(state: dict) -> None:
    rx, tx, uptime = read_router()
    t = now()
    state["router"] = {"uptime_s": uptime, "ts": t.isoformat(timespec="seconds")}
    last = state.get("wan_last")
    daily = state.setdefault("wan_daily", {})
    if last:
        # Counters reset on router reboot (and could wrap): then the new value is
        # everything since the reset, which is the best we can do.
        drx = rx - last["rx"] if rx >= last["rx"] else rx
        dtx = tx - last["tx"] if tx >= last["tx"] else tx
        # The interval counts toward the day it started on, so the 00:00 sample's
        # bytes (23:00-24:00) land on yesterday. A gap of more than a day (claudesrv
        # down) all lands on its first day: the total is right, the split isn't.
        day = dt.datetime.fromisoformat(last["ts"]).astimezone(TZ).date().isoformat()
        d = daily.setdefault(day, {"rx": 0, "tx": 0})
        d["rx"] += drx
        d["tx"] += dtx
    state["wan_last"] = {"rx": rx, "tx": tx, "ts": t.isoformat(timespec="seconds")}
    state["wan_daily"] = prune_days(daily)
    log(f"wan sample rx={rx} tx={tx} uptime={uptime}")


# ---------------------------------------------------------------- Uptime Kuma (/metrics)

def kuma_statuses() -> list[int]:
    """monitor_status value per monitor: 1 up, 0 down, 2 pending, 3 maintenance."""
    base = env("KUMA_URL", required=True).rstrip("/")
    req = urllib.request.Request(f"{base}/metrics")
    # Kuma API keys go in as the basic-auth password with an empty username.
    import base64
    token = base64.b64encode(f":{env('KUMA_API_KEY', required=True)}".encode()).decode()
    req.add_header("Authorization", f"Basic {token}")
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode()
    out = []
    for line in text.splitlines():
        if line.startswith("monitor_status{"):
            out.append(int(float(line.rsplit(" ", 1)[1])))
    if not out:
        raise RuntimeError("no monitor_status lines in Kuma metrics")
    return out


def sample_kuma(state: dict) -> None:
    st = kuma_statuses()
    t = now()
    counted = [x for x in st if x in (0, 1)]          # pending / maintenance don't count either way
    day = state.setdefault("kuma_daily", {}).setdefault(t.date().isoformat(), {"checks": 0, "up": 0})
    day["checks"] += len(counted)
    day["up"] += sum(counted)
    state["kuma_daily"] = prune_days(state["kuma_daily"])
    state["kuma_last"] = {"monitors": len(st), "up": sum(x == 1 for x in st), "ts": t.isoformat(timespec="seconds")}
    log(f"kuma sample monitors={len(st)} up={state['kuma_last']['up']}")


def cmd_sample(state: dict) -> bool:
    ok = True
    for name, fn in (("router", sample_wan), ("kuma", sample_kuma)):
        if name == "kuma" and not env("KUMA_URL"):
            continue
        try:
            fn(state)
        except Exception as e:
            ok = False
            log(f"{name} sample failed: {e}")
    return ok


# ---------------------------------------------------------------- speed test (Ookla CLI)

def cmd_speedtest(state: dict) -> None:
    exe = env("SPEEDTEST_BIN", "/opt/homelab-stats/speedtest")
    # The CLI writes its license acceptance under $HOME, which is read-only for the unit.
    e = dict(os.environ, HOME=str(STATE_DIR))
    out = subprocess.run([exe, "--accept-license", "--accept-gdpr", "--format=json"], env=e,
                         capture_output=True, text=True, timeout=180, check=True).stdout
    res = None
    for line in out.splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if isinstance(j, dict) and j.get("type") == "result":
            res = j
    if not res:
        raise RuntimeError(f"no result in speedtest output: {out[-300:]!r}")
    t = now()
    # bandwidth is bytes/s. Server, ISP and IP in the result are deliberately ignored.
    r = {
        "down_mbps": round(float(res["download"]["bandwidth"]) * 8 / 1e6, 1),
        "up_mbps": round(float(res["upload"]["bandwidth"]) * 8 / 1e6, 1),
        "ping_ms": round(float(res["ping"]["latency"]), 1),
    }
    daily = state.setdefault("speed_daily", {})
    daily[t.date().isoformat()] = r
    state["speed_daily"] = prune_days(daily)
    state["speed_last"] = {**r, "ts": t.isoformat(timespec="seconds")}
    log(f"speedtest {r}")


# ---------------------------------------------------------------- TrueNAS (JSON-RPC over wss)

class TrueNAS:
    def __init__(self) -> None:
        import websocket  # python3-websocket

        host = env("TRUENAS_HOST", "192.168.73.98")
        sslopt = {}
        if env("TRUENAS_VERIFY_TLS", "0") != "1":
            # Self-signed UI cert on the LAN. Never fall back to ws:// - TrueNAS revokes
            # an API key that is ever sent over plain HTTP.
            sslopt = {"cert_reqs": ssl.CERT_NONE, "check_hostname": False}
        self.ws = websocket.create_connection(f"wss://{host}/api/current", timeout=30, sslopt=sslopt)
        self.n = 0
        res = self.call("auth.login_ex", {
            "mechanism": "API_KEY_PLAIN",
            "username": env("TRUENAS_USER", "audit"),
            "api_key": env("TRUENAS_API_KEY", required=True),
        })
        if not isinstance(res, dict) or res.get("response_type") != "SUCCESS":
            raise RuntimeError(f"TrueNAS login failed: {res!r:.200}")

    def call(self, method: str, *params):
        self.n += 1
        mid = self.n
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": list(params)}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") != mid:
                continue  # notifications / events
            if "error" in msg:
                raise RuntimeError(f"{method}: {json.dumps(msg['error'])[:300]}")
            return msg.get("result")

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def ts_of(v) -> dt.datetime | None:
    """TrueNAS dates come as {"$date": epoch_ms}, epoch numbers, or ISO strings."""
    if v is None:
        return None
    if isinstance(v, dict) and "$date" in v:
        v = v["$date"]
    if isinstance(v, (int, float)):
        return dt.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, TZ)
    if isinstance(v, str):
        try:
            return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(TZ)
        except ValueError:
            return None
    return None


def collect_truenas(state: dict) -> tuple[dict, dict, dict]:
    tn = TrueNAS()
    try:
        pools = tn.call("pool.query") or []
        disks = tn.call("disk.query") or []
        repl = tn.call("replication.query") or []
        rsync = tn.call("rsynctask.query") or []
        try:
            nas = truenas_extras(tn, pools)
        except Exception as e:
            nas = None
            log(f"truenas extras failed: {e}")
    finally:
        tn.close()

    media_name = env("MEDIA_POOL", "media-pool")
    total_size = total_used = 0
    media = None
    for p in pools:
        size = int(p.get("size") or 0)
        used = int(p.get("allocated") or 0)
        total_size += size
        total_used += used
        if p.get("name") == media_name:
            media = {"size": size, "used": used, "healthy": bool(p.get("healthy"))}

    today = now().date().isoformat()
    hist = state.setdefault("media_used_daily", {})
    if media:
        hist[today] = media["used"]  # last value of the day wins
    state["media_used_daily"] = prune_days(hist)

    storage = {
        "pools": len(pools),
        "all_healthy": all(bool(p.get("healthy")) for p in pools) if pools else None,
        "total": {"size": total_size, "used": total_used},
        "media": {"size": media["size"], "used": media["used"]} if media else None,
        "media_used_daily": [
            {"date": d, "used": int(u)} for d, u in sorted(state["media_used_daily"].items())
        ][-PUBLISH_STORAGE_DAYS:],
    }

    kinds = [str(d.get("type") or "").upper() for d in disks]
    drives = {
        "count": len(disks),
        "hdd": sum(k == "HDD" for k in kinds),
        "ssd": sum(k == "SSD" for k in kinds),
        "raw_bytes": sum(int(d.get("size") or 0) for d in disks),
    }

    # Backups: ZFS replication + rsync tasks on Nastalgia (both push to truebak).
    ok = True
    jobs = 0
    last_good: list[dt.datetime] = []
    for r in repl:
        if not r.get("enabled", True):
            continue
        jobs += 1
        st = r.get("state") or {}
        s = str(st.get("state") or "").upper()
        when = ts_of(st.get("datetime"))
        if s in ("SUCCESS", "FINISHED"):
            if when:
                last_good.append(when)
        elif s not in ("RUNNING", "PENDING", "WAITING"):
            ok = False
    for r in rsync:
        if not r.get("enabled", True):
            continue
        jobs += 1
        job = r.get("job") or {}
        s = str(job.get("state") or "").upper()
        when = ts_of(job.get("time_finished"))
        if s == "SUCCESS":
            if when:
                last_good.append(when)
        elif s not in ("RUNNING", "WAITING", ""):
            ok = False
    # Oldest of the per-task latest successes: if one job is stale, it shows.
    backups = {
        "ok": ok,
        "jobs": jobs,
        "last_success": min(last_good).isoformat(timespec="minutes") if last_good else None,
    }
    return storage, drives, backups, nas


def truenas_extras(tn: TrueNAS, pools: list) -> dict:
    info = tn.call("system.info") or {}
    apps = tn.call("app.query") or []
    vms = tn.call("vm.query") or []
    snaps = tn.call("pool.snapshot.query", [], {"count": True})
    # Oldest of each pool's latest scrub (a pool whose last scan was a resilver is skipped).
    scrubs, scrub_errors = [], 0
    for p in pools:
        scan = p.get("scan") or {}
        if str(scan.get("function") or "").upper() == "SCRUB":
            when = ts_of(scan.get("end_time"))
            if when:
                scrubs.append(when)
            scrub_errors += int(scan.get("errors") or 0)
    return {
        "uptime_s": int(float(info.get("uptime_seconds") or 0)),
        "apps": len(apps),
        "apps_running": sum(str(a.get("state") or "").upper() == "RUNNING" for a in apps),
        "vms": len(vms),
        "vms_running": sum(str((v.get("status") or {}).get("state") or "").upper() == "RUNNING" for v in vms),
        "snapshots": int(snaps) if isinstance(snaps, int) else len(snaps or []),
        "last_scrub": min(scrubs).isoformat(timespec="minutes") if scrubs else None,
        "scrub_errors": scrub_errors,
    }


# ---------------------------------------------------------------- Scrutiny (SMART)

def http_json(url: str, method: str = "GET", body: dict | None = None,
              headers: dict | None = None, verify: bool = True):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/json", **({"Content-Type": "application/json"} if data else {}),
        **(headers or {}),
    })
    ctx = None
    if url.startswith("https://") and not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def collect_scrutiny() -> dict:
    base = env("SCRUTINY_URL", "http://192.168.73.98:31054").rstrip("/")
    summary = (http_json(f"{base}/api/summary") or {}).get("data", {}).get("summary", {}) or {}
    hours = 0
    passing = failing = 0
    for item in summary.values():
        dev = item.get("device") or {}
        smart = item.get("smart") or {}
        hours += int(smart.get("power_on_hours") or 0)
        # Scrutiny device_status: 0 = passed, anything else = failed (bit flags).
        if int(dev.get("device_status") or 0) == 0:
            passing += 1
        else:
            failing += 1
    return {"tracked": len(summary), "passing": passing, "failing": failing, "power_on_hours": hours}


# ---------------------------------------------------------------- Pi-hole v6

def piholes() -> list[tuple[str, str]]:
    out = []
    for i in range(1, 10):
        url = env(f"PIHOLE{i}_URL")
        if not url:
            continue
        out.append((url.rstrip("/"), env(f"PIHOLE{i}_PASSWORD", required=True)))
    return out


def pihole_summary(url: str, password: str) -> dict:
    verify = env("PIHOLE_VERIFY_TLS", "0") == "1"
    auth = http_json(f"{url}/api/auth", "POST", {"password": password}, verify=verify)
    sid = ((auth or {}).get("session") or {}).get("sid")
    if not sid:
        raise RuntimeError("pihole auth failed")
    try:
        return http_json(f"{url}/api/stats/summary", headers={"X-FTL-SID": sid}, verify=verify) or {}
    finally:
        # v6 has a small session pool; always log out.
        try:
            http_json(f"{url}/api/auth", "DELETE", headers={"X-FTL-SID": sid}, verify=verify)
        except Exception:
            pass


def collect_dns(state: dict) -> dict:
    total = blocked = 0
    blocklist = 0
    n = 0
    for url, pw in piholes():
        s = pihole_summary(url, pw)
        q = s.get("queries") or {}
        total += int(q.get("total") or 0)
        blocked += int(q.get("blocked") or 0)
        blocklist = max(blocklist, int((s.get("gravity") or {}).get("domains_being_blocked") or 0))
        n += 1
    if n == 0:
        raise RuntimeError("no Pi-holes configured")

    # The run just after midnight records "yesterday" from the rolling 24h window.
    t = now()
    daily = state.setdefault("dns_daily", {})
    if t.hour < 4:
        day = (t.date() - dt.timedelta(days=1)).isoformat()
        daily.setdefault(day, {"total": total, "blocked": blocked})
    state["dns_daily"] = prune_days(daily)

    return {
        "resolvers": n,
        "last24h": {"total": total, "blocked": blocked},
        "blocklist_domains": blocklist,
        "daily": [{"date": d, **v} for d, v in sorted(state["dns_daily"].items())][-PUBLISH_DAYS:],
    }


# ---------------------------------------------------------------- Tautulli (Plex history)

def tautulli(cmd: str, **params):
    q = urllib.parse.urlencode({"apikey": env("TAUTULLI_API_KEY", required=True), "cmd": cmd, **params})
    r = (http_json(f"{env('TAUTULLI_URL', required=True).rstrip('/')}/api/v2?{q}") or {}).get("response") or {}
    if r.get("result") != "success":
        raise RuntimeError(f"tautulli {cmd}: {str(r.get('message'))[:200]}")
    return r.get("data")


# Tautulli's series names mapped to our own labels; anything else (and "Total") is summed only.
PLAY_KINDS = {"Movies": "movies", "TV": "tv", "Music": "music", "Live TV": "live"}
STREAM_KINDS = {"Direct Play": "direct_play", "Direct Stream": "direct_stream", "Transcode": "transcode"}


def plays_by_date(days: int, y_axis: str) -> dict[str, dict[str, int]]:
    """{date: {"total": n, "movies": n, ...}} from get_plays_by_date."""
    d = tautulli("get_plays_by_date", time_range=days, y_axis=y_axis) or {}
    dates = [str(x)[:10] for x in d.get("categories") or []]
    out = {dd: {"total": 0} for dd in dates}
    for series in d.get("series") or []:
        name = series.get("name")
        if name == "Total":
            continue
        for dd, v in zip(dates, series.get("data") or []):
            v = int(v or 0)
            out[dd]["total"] += v
            if name in PLAY_KINDS:
                out[dd][PLAY_KINDS[name]] = out[dd].get(PLAY_KINDS[name], 0) + v
    return out


def collect_plex() -> dict:
    lib = {"movies": 0, "shows": 0, "episodes": 0, "artists": 0, "albums": 0, "tracks": 0}
    for s in tautulli("get_libraries") or []:
        if not int(s.get("is_active") or 0):
            continue
        n = lambda k: int(s.get(k) or 0)
        kind = s.get("section_type")
        if kind == "movie":
            lib["movies"] += n("count")
        elif kind == "show":
            lib["shows"] += n("count")
            lib["episodes"] += n("child_count")
        elif kind == "artist":
            lib["artists"] += n("count")
            lib["albums"] += n("parent_count")
            lib["tracks"] += n("child_count")

    # All-time totals: from the first play in history to today.
    first = ((tautulli("get_history", length=1, order_column="date", order_dir="asc") or {}).get("data") or [{}])[0]
    since = ts_of(first.get("date"))
    today = now().date()
    span = (today - since.date()).days + 1 if since else 1
    all_plays = plays_by_date(span, "plays")
    all_secs = plays_by_date(span, "duration")

    # Daily series: whole days only (today is still in progress).
    plays = plays_by_date(PUBLISH_DAYS + 1, "plays")
    secs = plays_by_date(PUBLISH_DAYS + 1, "duration")
    daily = [
        {"date": dd, "plays": v["total"], "watched_s": secs.get(dd, {}).get("total", 0),
         **{k: v.get(k, 0) for k in ("movies", "tv", "music")}}
        for dd, v in sorted(plays.items()) if dd < today.isoformat()
    ][-PUBLISH_DAYS:]

    st = tautulli("get_plays_by_stream_type", time_range=30) or {}
    streams = {v: 0 for v in STREAM_KINDS.values()}
    for series in st.get("series") or []:
        if series.get("name") in STREAM_KINDS:
            streams[STREAM_KINDS[series["name"]]] += sum(int(x or 0) for x in series.get("data") or [])

    top = tautulli("get_home_stats", stat_id="top_users", time_range=30, stats_count=1000) or {}

    return {
        "library": lib,
        "all_time": {
            "since": since.date().isoformat() if since else None,
            "plays": sum(v["total"] for v in all_plays.values()),
            "watched_s": sum(v["total"] for v in all_secs.values()),
        },
        "last30": {
            "plays": sum(v["plays"] for v in daily),
            "watched_s": sum(v["watched_s"] for v in daily),
            "viewers": len(top.get("rows") or []),
            "streams": streams,
        },
        "daily": daily,
    }


# ---------------------------------------------------------------- publish

def wan_section(state: dict) -> dict:
    today = now().date().isoformat()
    days = [(d, v) for d, v in sorted((state.get("wan_daily") or {}).items()) if d < today]
    return {"daily": [{"date": d, "rx": int(v["rx"]), "tx": int(v["tx"])} for d, v in days][-PUBLISH_DAYS:]}


def minutes(ts: str | None) -> str | None:
    return dt.datetime.fromisoformat(ts).astimezone(TZ).isoformat(timespec="minutes") if ts else None


def router_section(state: dict) -> dict | None:
    r = state.get("router")
    return {"uptime_s": int(r["uptime_s"])} if r else None


def services_section(state: dict) -> dict | None:
    last = state.get("kuma_last")
    if not last:
        return None
    days = last_days(state.get("kuma_daily") or {}, before=now().date().isoformat())
    checks = sum(v["checks"] for _, v in days)
    up = sum(v["up"] for _, v in days)
    return {
        "monitors": int(last["monitors"]),
        "up": int(last["up"]),
        "availability_30d": round(100 * up / checks, 2) if checks else None,
        "daily": [{"date": d, "availability": round(100 * v["up"] / v["checks"], 2)}
                  for d, v in days if v["checks"]],
    }


def speed_section(state: dict) -> dict | None:
    last = state.get("speed_last")
    if not last:
        return None
    return {
        "latest": {k: last[k] for k in ("down_mbps", "up_mbps", "ping_ms")},
        "daily": [{"date": d, **v} for d, v in last_days(state.get("speed_daily") or {})],
    }


def wan_as_of(state: dict) -> str | None:
    """Time of the last hourly sample, so a dead sampler shows as stale on the page."""
    ts = (state.get("wan_last") or {}).get("ts")
    if not ts:
        return None
    return dt.datetime.fromisoformat(ts).astimezone(TZ).isoformat(timespec="minutes")


def build_public(state: dict) -> dict:
    prev = state.get("last_public") or {}
    sections = dict(prev.get("sections") or {})
    errors = []
    t = now().isoformat(timespec="minutes")

    def put(name: str, value: dict, as_of: str | None = None) -> None:
        sections[name] = {"as_of": as_of or t, **value}

    try:
        storage, drives, backups, nas = collect_truenas(state)
        put("storage", storage)
        drives["replaced"] = int(env("DRIVES_REPLACED", "0") or 0)
        put("drives", drives)
        put("backups", backups)
        if nas:
            put("nas", nas)
        else:
            errors.append("nas")
    except Exception as e:
        errors.append("truenas")
        log(f"truenas failed: {e}\n{traceback.format_exc()}")
    if env("TAUTULLI_URL"):
        try:
            put("plex", collect_plex())
        except Exception as e:
            errors.append("plex")
            log(f"tautulli failed: {e}\n{traceback.format_exc()}")
    try:
        put("smart", collect_scrutiny())
    except Exception as e:
        errors.append("smart")
        log(f"scrutiny failed: {e}")
    try:
        put("dns", collect_dns(state))
    except Exception as e:
        errors.append("dns")
        log(f"pihole failed: {e}")
    put("wan", wan_section(state), wan_as_of(state))
    # Sections built from what the hourly/daily jobs stored: as_of is when they last ran.
    for name, value, ts in (
        ("router", router_section(state), (state.get("router") or {}).get("ts")),
        ("services", services_section(state), (state.get("kuma_last") or {}).get("ts")),
        ("speed", speed_section(state), (state.get("speed_last") or {}).get("ts")),
    ):
        if value:
            put(name, value, minutes(ts))

    pub = {"schema": SCHEMA, "generated": t, "sections": sections}
    state["last_public"] = pub
    if errors:
        log(f"sections carried forward from last run: {', '.join(errors)}")
    return pub


def git(repo: Path, *args: str) -> str:
    key = env("DEPLOY_KEY", required=True)
    e = dict(os.environ, GIT_SSH_COMMAND=f"ssh -i {key} -o IdentitiesOnly=yes -o BatchMode=yes")
    return subprocess.run(["git", "-C", str(repo), *args], env=e, capture_output=True,
                          text=True, timeout=120, check=True).stdout


def push(pub: dict) -> None:
    # public.json lives at the root of its own orphan branch, so the 6 commits a
    # day stay out of main's history. Page URL:
    #   https://raw.githubusercontent.com/OnlyHalfTheTime/homelab-stats/data/public.json
    repo = Path(env("REPO_DIR", str(STATE_DIR / "repo")))
    branch = env("DATA_BRANCH", "data")
    git(repo, "checkout", "--quiet", branch)
    git(repo, "pull", "--rebase", "--quiet", "origin", branch)
    atomic_write(repo / "public.json", json.dumps(pub, indent=1, sort_keys=True))
    git(repo, "add", "public.json")
    if not git(repo, "status", "--porcelain", "public.json").strip():
        log("no change")
        return
    git(repo, "-c", "user.name=homelab-stats", "-c", "user.email=homelab-stats@users.noreply.github.com",
        "commit", "--quiet", "-m", f"stats {pub['generated']}")
    git(repo, "push", "--quiet", "origin", f"HEAD:{branch}")
    log("pushed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["sample", "speedtest", "publish"])
    ap.add_argument("--dry-run", action="store_true", help="publish: print JSON, don't push or save state")
    a = ap.parse_args()

    with state_lock():
        state = load_state()
        if a.cmd == "sample":
            ok = cmd_sample(state)
            save_state(state)
            return 0 if ok else 1
        if a.cmd == "speedtest":
            cmd_speedtest(state)
            save_state(state)
            return 0

        pub = build_public(state)
        if a.dry_run:
            print(json.dumps(pub, indent=1, sort_keys=True))
            return 0
        save_state(state)
    push(pub)
    return 0


if __name__ == "__main__":
    sys.exit(main())
