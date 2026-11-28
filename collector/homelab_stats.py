#!/usr/bin/env python3
"""Homelab stats collector for dansagner.com/stats/.

Runs on claudesrv as the unprivileged `stats` user, from systemd timers:

  homelab_stats.py sample    hourly   WAN byte counters from the MikroTik -> local state
  homelab_stats.py publish   every 4h collect everything, write public.json, git push

Only aggregate numbers are published. Nothing read from an API is copied into the
output as a string: every published field is built here from numbers we computed,
dates we formatted, or labels defined in this file. No hostnames, IPs, pool names,
dataset names, serials, versions or per-service detail.

Config comes from the environment (systemd EnvironmentFile=/etc/homelab-stats/env).
Stdlib only, plus python3-websocket (websocket-client) for TrueNAS JSON-RPC.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import ssl
import subprocess
import sys
import tempfile
import traceback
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


def prune_days(series: dict, keep: int = KEEP_DAYS) -> dict:
    cutoff = (now().date() - dt.timedelta(days=keep)).isoformat()
    return {d: v for d, v in series.items() if d >= cutoff}


# ---------------------------------------------------------------- MikroTik (WAN counters)

def read_wan_counters() -> tuple[int, int]:
    """Return (rx_bytes, tx_bytes) of the WAN interface via SSH as the read-only user."""
    iface = env("WAN_IFACE", "EtherWAN1")
    if not iface.replace("-", "").replace("_", "").isalnum():
        raise ValueError("WAN_IFACE has unexpected characters")
    cmd = [
        "ssh", "-i", env("ROUTER_SSH_KEY", required=True),
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=10",
        env("ROUTER_SSH", "collector@192.168.73.1"),
        f':put [/interface get [find name="{iface}"] rx-byte]; '
        f':put [/interface get [find name="{iface}"] tx-byte]',
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True).stdout
    nums = [int(x) for x in out.replace("\r", "").split() if x.isdigit()]
    if len(nums) != 2:
        raise ValueError(f"unexpected router output: {out!r}")
    return nums[0], nums[1]


def cmd_sample(state: dict) -> None:
    rx, tx = read_wan_counters()
    t = now()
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
    log(f"wan sample rx={rx} tx={tx}")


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
    return storage, drives, backups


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


# ---------------------------------------------------------------- publish

def wan_section(state: dict) -> dict:
    today = now().date().isoformat()
    days = [(d, v) for d, v in sorted((state.get("wan_daily") or {}).items()) if d < today]
    return {"daily": [{"date": d, "rx": int(v["rx"]), "tx": int(v["tx"])} for d, v in days][-PUBLISH_DAYS:]}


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
        storage, drives, backups = collect_truenas(state)
        put("storage", storage)
        drives["replaced"] = int(env("DRIVES_REPLACED", "0") or 0)
        put("drives", drives)
        put("backups", backups)
    except Exception as e:
        errors.append("truenas")
        log(f"truenas failed: {e}\n{traceback.format_exc()}")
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
    ap.add_argument("cmd", choices=["sample", "publish"])
    ap.add_argument("--dry-run", action="store_true", help="publish: print JSON, don't push or save state")
    a = ap.parse_args()

    state = load_state()
    if a.cmd == "sample":
        cmd_sample(state)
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
