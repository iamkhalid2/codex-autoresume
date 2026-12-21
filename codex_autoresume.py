#!/usr/bin/env python3
"""
codex-autoresume: continue Codex desktop-app threads automatically when a usage limit resets.

Everything here goes through mechanisms the Codex app itself ships; nothing is patched or injected.

  1. Detect   Tail Codex's session logs (~/.codex/sessions/**/rollout-*.jsonl). A turn that died at
              the limit ends with a `task_complete` event whose error.codex_error_info is
              "usage_limit_exceeded". Sub-agent threads are skipped; their parent is resumed.
  2. Reset    The account-wide `token_count` rate-limit snapshot that reached 100% carries the exact
              `resets_at`; it is cross-checked against the "try again at ..." text of the error.
  3. Wait     Until the reset plus a buffer, holding off idle sleep with `caffeinate`.
  4. Confirm  Ask Codex's own app-server (`account/rateLimits/read`) whether ordinary usage is allowed
              again. The protocol says clients must not infer recovery from reset times alone.
  5. Resume   `codex queue --thread <id> --message ...` puts a follow-up in the thread's persistent
              queue; `open -g codex://threads/wake/<id>` makes the desktop app dispatch it. This is the
              app's own `wakeQueuedThread` route, and it works with the app closed or the screen locked.
  6. Verify   Watch the session log for the new turn; re-wake if needed and notify on failure.

Requires only the Python 3.9+ standard library and the Codex (ChatGPT) desktop app on macOS.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import glob
import json
import logging
import os
import plistlib
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid

VERSION = "1.0.0"
LABEL = "local.codex-autoresume"
DESKTOP_ORIGINATOR = "Codex Desktop"
DEFAULT_MESSAGE = "Continue where you left off. (Your Codex usage limit has reset.)"
# codex_error_info values that mean "your plan's usage window is exhausted". Credit depletion and
# transient 429s are deliberately excluded: waiting does not fix the first, Codex retries the second.
LIMIT_CODES = {"usage_limit_exceeded", "usagelimitexceeded", "usage_limit_reached", "usagelimitreached"}
FALLBACK_WAIT = 30 * 60  # when neither a snapshot nor the message gives a reset time
CODEX_CANDIDATES = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
    "~/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "~/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
)
HOME = os.path.expanduser("~")

log = logging.getLogger("codex-autoresume")


# --------------------------------------------------------------------------- paths & small helpers


class Paths:
    def __init__(self, codex_home: str | None = None, app_dir: str | None = None):
        self.codex_home = os.path.expanduser(codex_home or os.environ.get("CODEX_HOME") or "~/.codex")
        self.app_dir = os.path.expanduser(
            app_dir or os.environ.get("CODEX_AUTORESUME_HOME") or "~/Library/Application Support/codex-autoresume"
        )
        self.sessions = os.path.join(self.codex_home, "sessions")
        self.state_file = os.path.join(self.app_dir, "state.json")
        self.lock_file = os.path.join(self.app_dir, "run.lock")
        self.cancel_dir = os.path.join(self.app_dir, "cancel")
        self.log_file = os.path.expanduser("~/Library/Logs/codex-autoresume.log")
        self.plist = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")

    def db(self, stem: str) -> str | None:
        """Newest versioned Codex database, e.g. queue_1.sqlite or state_5.sqlite."""
        best, best_n = None, -1
        for p in glob.glob(os.path.join(self.codex_home, f"{stem}_*.sqlite")):
            m = re.search(rf"{re.escape(stem)}_(\d+)\.sqlite$", p)
            if m and int(m.group(1)) > best_n:
                best, best_n = p, int(m.group(1))
        return best


def find_codex() -> str | None:
    env = os.environ.get("CODEX_AUTORESUME_CODEX_BIN")
    if env:
        return env
    for c in CODEX_CANDIDATES:
        p = os.path.expanduser(c)
        if os.access(p, os.X_OK):
            return p
    return shutil.which("codex")


def ro_query(db: str | None, sql: str, args: tuple = ()) -> list[dict] | None:
    """Read-only query against a live Codex SQLite database; None if unavailable."""
    if not db or not os.path.exists(db):
        return None
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=3)
        try:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()
    except sqlite3.Error as e:
        log.debug("sqlite read failed on %s: %s", db, e)
        return None


def thread_row(paths: Paths, tid: str) -> dict | None:
    rows = ro_query(paths.db("state"), "SELECT * FROM threads WHERE id = ?", (tid,))
    return rows[0] if rows else None


def thread_title(paths: Paths, tid: str) -> str:
    row = thread_row(paths, tid) or {}
    for key in ("name", "title", "preview", "first_user_message"):
        val = (row.get(key) or "").strip()
        if val:
            val = " ".join(val.split())
            return val if len(val) <= 60 else val[:57] + "..."
    return tid[:13]


def queued_count(paths: Paths, tid: str) -> int | None:
    rows = ro_query(paths.db("queue"), "SELECT COUNT(*) AS n FROM queued_items WHERE thread_id = ?", (tid,))
    return None if rows is None else int(rows[0]["n"])


def fmt_ts(ts: float | None, with_date: bool = False) -> str:
    if not ts:
        return "?"
    t = dt.datetime.fromtimestamp(ts)
    if with_date or t.date() != dt.date.today():
        return t.strftime("%b %d %H:%M:%S")
    return t.strftime("%H:%M:%S")


def fmt_clock(ts: float) -> str:
    t = dt.datetime.fromtimestamp(ts)
    s = t.strftime("%I:%M %p").lstrip("0")
    return s if t.date() == dt.date.today() else t.strftime("%a %b %d ") + s


def fmt_delta(seconds: float) -> str:
    seconds = int(abs(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = [f"{d}d"] if d else []
    if h:
        parts.append(f"{h}h")
    if m or not parts:
        parts.append(f"{m}m")
    return " ".join(parts)


# --------------------------------------------------------------------------- rollout log parsing

_TS_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$")
_RELEVANT = ('"session_meta"', '"task_started"', '"task_complete"', '"turn_aborted"', '"token_count"')


def parse_ts(s) -> float | None:
    m = _TS_RE.match(s or "")
    if not m:
        return None
    y, mo, d, h, mi, se, frac, tz = m.groups()
    t = dt.datetime(int(y), int(mo), int(d), int(h), int(mi), int(se), tzinfo=dt.timezone.utc).timestamp()
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        hh, mm = int(tz[1:3]), int(tz[-2:])
        t -= sign * (hh * 3600 + mm * 60)
    return t + (float("0." + frac) if frac else 0.0)


def is_usage_limit(err) -> bool:
    if not isinstance(err, dict):
        return False
    code = str(err.get("codex_error_info") or err.get("codexErrorInfo") or "").lower()
    if code in LIMIT_CODES:
        return True
    return bool(re.search(r"hit your usage limit", str(err.get("message", "")), re.I))


def parse_line(line: str) -> dict | None:
    """Normalize one rollout JSONL line into an event, or None if irrelevant."""
    if not any(k in line for k in _RELEVANT):
        return None
    try:
        o = json.loads(line)
    except ValueError:
        return None
    p = o.get("payload")
    if not isinstance(p, dict):
        return None
    ts = parse_ts(o.get("timestamp"))
    if o.get("type") == "session_meta":
        src = p.get("source")
        sub = p.get("thread_source") == "subagent" or (isinstance(src, dict) and "subagent" in src)
        return {"kind": "meta", "ts": ts, "id": p.get("id") or p.get("session_id"),
                "originator": p.get("originator"), "subagent": bool(sub), "cwd": p.get("cwd")}
    if ts is None or o.get("type") != "event_msg":
        return None
    t = p.get("type")
    turn, root = p.get("turn_id"), p.get("root_turn_id")
    nested = bool(turn and root and turn != root)
    if t == "task_started":
        trig = (p.get("turn_attribution") or {}).get("turn_trigger")
        return {"kind": "started", "ts": ts, "turn_id": turn, "nested": nested, "trigger": trig}
    if t == "task_complete":
        err = p.get("error")
        kind = ("limit" if is_usage_limit(err) else "error") if err else "ok"
        msg = err.get("message") if isinstance(err, dict) else (str(err) if err else None)
        return {"kind": kind, "ts": ts, "turn_id": turn, "nested": nested, "message": msg}
    if t == "turn_aborted":
        return {"kind": "aborted", "ts": ts, "turn_id": turn, "nested": nested, "message": p.get("reason")}
    if t == "token_count":
        rl = p.get("rate_limits")
        if not isinstance(rl, dict):
            return None
        wins = []
        for name in ("primary", "secondary"):
            w = rl.get(name)
            if isinstance(w, dict) and w.get("used_percent") is not None:
                wins.append({"name": name, "used": float(w["used_percent"]),
                             "resets_at": w.get("resets_at"), "minutes": w.get("window_minutes")})
        if not wins:
            return None
        return {"kind": "snapshot", "ts": ts, "limit_id": rl.get("limit_id"), "windows": wins}
    return None


class Tracker:
    """Incrementally follows every rollout file and keeps each thread's latest turn state."""

    def __init__(self, data: dict | None = None, keep_history: bool = False):
        d = data or {}
        self.files: dict = d.get("files", {})      # path -> {"offset": int, "thread": tid|None}
        self.threads: dict = d.get("threads", {})  # tid -> {path, originator, subagent, cwd, last}
        self.hot: list = d.get("hot", [])          # rate-limit windows seen at >= 100%
        self.history: dict | None = {} if keep_history else None

    def to_json(self) -> dict:
        return {"files": self.files, "threads": self.threads, "hot": self.hot}

    def scan(self, sessions_dir: str, max_age_s: float, now: float) -> None:
        seen = set()
        for dp, _dirs, fns in os.walk(sessions_dir):
            for fn in fns:
                if not (fn.startswith("rollout-") and fn.endswith(".jsonl")):
                    continue
                path = os.path.join(dp, fn)
                seen.add(path)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                rec = self.files.get(path)
                if rec is None:
                    # Files untouched for longer than max_age cannot hold a hit we would act on:
                    # remember their end so only future appends get read.
                    old = now - st.st_mtime > max_age_s
                    rec = self.files[path] = {"offset": st.st_size if old else 0, "thread": None}
                    if old:
                        continue
                if st.st_size < rec["offset"]:
                    rec["offset"] = 0  # rewritten
                if st.st_size > rec["offset"]:
                    self._read(path, rec)
        for gone in [p for p in self.files if p not in seen]:
            del self.files[gone]
        self.hot = [s for s in self.hot if s["ts"] >= now - 9 * 86400][-400:]

    def _read(self, path: str, rec: dict) -> None:
        try:
            with open(path, "rb") as f:
                if rec.get("thread") is None and rec["offset"] > 0:
                    first = f.readline().decode("utf-8", "replace")  # session_meta is line one
                    ev = parse_line(first)
                    if ev and ev["kind"] == "meta":
                        self.apply(path, rec, ev)
                f.seek(rec["offset"])
                chunk = f.read()
        except OSError as e:
            log.debug("cannot read %s: %s", path, e)
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return  # only a partial line so far
        rec["offset"] += end + 1
        for raw in chunk[: end + 1].split(b"\n"):
            if raw:
                ev = parse_line(raw.decode("utf-8", "replace"))
                if ev:
                    self.apply(path, rec, ev)

    def apply(self, path: str, rec: dict, ev: dict) -> None:
        kind = ev["kind"]
        if kind == "snapshot":
            for w in ev["windows"]:
                if w["used"] >= 100 and w.get("resets_at"):
                    self.hot.append({"ts": ev["ts"], "limit_id": ev.get("limit_id"),
                                     "name": w["name"], "resets_at": float(w["resets_at"])})
            return
        if kind == "meta":
            if not ev.get("id") or rec.get("thread"):
                return
            rec["thread"] = ev["id"]
            th = self.threads.setdefault(ev["id"], {})
            th.update(path=path, originator=ev.get("originator"), subagent=ev.get("subagent"), cwd=ev.get("cwd"))
            return
        tid = rec.get("thread")
        if not tid or ev.get("nested"):
            return
        th = self.threads.setdefault(tid, {"path": path})
        last = {k: ev[k] for k in ("kind", "ts", "turn_id", "trigger", "message") if ev.get(k) is not None}
        th["last"] = last
        if self.history is not None:
            self.history.setdefault(tid, []).append(last)


# --------------------------------------------------------------------------- reset-time logic

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_AT_RE = re.compile(
    r"try again at\s+(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<year>\d{4}),?\s+)?"
    r"(?P<h>\d{1,2}):(?P<m>\d{2})\s*(?P<ampm>[AaPp])\.?\s*[Mm]\.?", re.I)
_IN_RE = re.compile(r"try again in\s+(?P<spec>(?:\d+\s*[a-z]+[\s,]*(?:and\s+)?)+)", re.I)
_UNIT = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def reset_from_message(msg: str, hit_ts: float) -> float | None:
    """Parse Codex's 'try again at 5:06 AM' / 'try again at Dec 23rd, 2026 3:00 PM' / 'try again in 2h'.

    Clock times are shown rounded down to the minute (a 13:24:52 reset reads "1:24 PM"), so the
    end of that minute is returned to never fire early.
    """
    m = _AT_RE.search(msg or "")
    if m:
        hour = int(m["h"]) % 12 + (12 if m["ampm"].lower() == "p" else 0)
        minute = int(m["m"])
        hit_local = dt.datetime.fromtimestamp(hit_ts)  # Codex formats the time in local time
        month = _MONTHS.get((m["mon"] or "")[:3].lower())
        if m["mon"] and month:
            try:
                return hit_local.replace(year=int(m["year"]), month=month, day=int(m["day"]),
                                         hour=hour, minute=minute, second=59, microsecond=0).timestamp()
            except ValueError:
                return None
        cand = hit_local.replace(hour=hour, minute=minute, second=59, microsecond=0)
        if cand.timestamp() < hit_ts - 60:
            cand += dt.timedelta(days=1)
        return cand.timestamp()
    m = _IN_RE.search(msg or "")
    if m:
        total = 0
        for n, unit in re.findall(r"(\d+)\s*([a-z]+)", m["spec"], re.I):
            mult = _UNIT.get(unit[0].lower())
            if mult:
                total += int(n) * mult
        return hit_ts + total if total else None
    return None


def reset_for_hit(hit_ts: float, message: str | None, hot: list) -> tuple[float | None, str]:
    """Best reset time for a hit, from the 100% snapshot's resets_at and the error message's time.

    A thread's own last snapshot can be stale (in real logs the parent showed 85% while its sub-agent
    hit 100%), so account-wide snapshots near the hit are used. The snapshot is exact to the second;
    the message only to the minute. If the message's minute agrees with the snapshot, the snapshot
    wins; if the message points materially later, another window (e.g. weekly) binds and it wins.
    """
    snaps = [s["resets_at"] for s in hot
             if hit_ts - 900 <= s["ts"] <= hit_ts + 120 and s["resets_at"] > hit_ts - 60]
    snap_reset = max(snaps) if snaps else None
    msg_reset = reset_from_message(message or "", hit_ts)
    if msg_reset is not None and msg_reset <= hit_ts - 60:
        msg_reset = None
    if snap_reset and msg_reset:
        if msg_reset - 59 <= snap_reset + 1:
            return snap_reset, "rate-limit snapshot (matches error message)"
        return msg_reset, "error message (later than the snapshot)"
    if snap_reset:
        return snap_reset, "rate-limit snapshot"
    if msg_reset:
        return msg_reset, "error message"
    return None, "unknown"


# --------------------------------------------------------------------------- Codex app-server probe


def probe_rate_limits(codex_bin: str, timeout: float = 30.0) -> dict | None:
    """Ask a short-lived `codex app-server` for live limits. Read-only; touches no thread."""
    try:
        proc = subprocess.Popen([codex_bin, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, cwd=HOME)
    except OSError as e:
        log.warning("cannot start codex app-server: %s", e)
        return None
    deadline = time.time() + timeout
    buf = b""

    def send(obj: dict) -> None:
        proc.stdin.write((json.dumps(obj) + "\n").encode())
        proc.stdin.flush()

    def recv(req_id: int) -> dict | None:
        nonlocal buf
        while time.time() < deadline:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("id") == req_id:
                    return obj
            ready, _, _ = select.select([proc.stdout], [], [], 0.5)
            if ready:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    return None
                buf += chunk
        return None

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "codex-autoresume", "version": VERSION}}})
        if not recv(1):
            return None
        send({"jsonrpc": "2.0", "method": "initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read",
              "params": {"excludeResetCreditDetails": True}})
        resp = recv(2)
    except (OSError, ValueError) as e:
        log.warning("codex app-server probe failed: %s", e)
        return None
    finally:
        try:
            proc.stdin.close()
            proc.terminate()
            proc.wait(5)
        except Exception:
            proc.kill()
    if not resp or "result" not in resp:
        return None
    res = resp["result"]
    snaps = [res.get("rateLimits") or {}] + list((res.get("rateLimitsByLimitId") or {}).values())
    windows, seen = [], set()
    for snap in snaps:
        for name in ("primary", "secondary"):
            w = (snap or {}).get(name)
            if not isinstance(w, dict):
                continue
            key = (snap.get("limitId"), name)
            if key in seen:
                continue
            seen.add(key)
            windows.append({"limit_id": snap.get("limitId"), "name": name, "used": w.get("usedPercent"),
                            "resets_at": w.get("resetsAt"), "minutes": w.get("windowDurationMins")})
    return {"allowed": res.get("ordinaryUsageAllowed"), "windows": windows}


# --------------------------------------------------------------------------- the watcher


class Config:
    def __init__(self, **kw):
        self.poll = float(kw.get("poll", 15))
        self.buffer = float(kw.get("buffer", 60))
        self.message = kw.get("message") or DEFAULT_MESSAGE
        self.all_sources = bool(kw.get("all_sources", False))
        self.dry_run = bool(kw.get("dry_run", False))
        self.notify = bool(kw.get("notify", True))
        self.caffeinate = bool(kw.get("caffeinate", True))
        self.catch_up_hours = float(kw.get("catch_up_hours", 0))
        self.max_attempts = int(kw.get("max_attempts", 6))
        self.wake_timeout = float(kw.get("wake_timeout", 90))
        self.max_wakes = int(kw.get("max_wakes", 3))
        self.max_age_days = float(kw.get("max_age_days", 8))


class Deps:
    """Side effects, isolated so tests can replace them."""

    def __init__(self, codex_bin: str | None, open_bin: str | None = None):
        self.codex_bin = codex_bin
        self.open_bin = open_bin or os.environ.get("CODEX_AUTORESUME_OPEN_BIN") or "/usr/bin/open"

    def now(self) -> float:
        return time.time()

    def probe(self) -> dict | None:
        return probe_rate_limits(self.codex_bin) if self.codex_bin else None

    def run(self, argv: list, **kw) -> subprocess.CompletedProcess:
        return subprocess.run(argv, capture_output=True, text=True, **kw)

    def notify(self, title: str, msg: str) -> None:
        subprocess.run(["osascript", "-e", "on run argv",
                        "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
                        "-e", "end run", msg, title], capture_output=True, timeout=15)


class DispatchError(Exception):
    pass


def load_state(paths: Paths) -> dict:
    try:
        with open(paths.state_file) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(paths: Paths, state: dict) -> None:
    os.makedirs(paths.app_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=paths.app_dir, prefix=".state-")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, paths.state_file)


class Watcher:
    def __init__(self, cfg: Config, paths: Paths, deps: Deps, state: dict | None = None):
        self.cfg, self.paths, self.deps = cfg, paths, deps
        st = load_state(paths) if state is None else state
        self.tracker = Tracker(st.get("tracker"))
        self.pending: dict = st.get("pending", {})
        self.handled: dict = st.get("handled", {})  # tid -> turn id of the last hit already dealt with
        self.events: list = st.get("events", [])
        self.since: float = st.get("since") or (deps.now() - cfg.catch_up_hours * 3600)
        self._caff: subprocess.Popen | None = None

    # ---- persistence & reporting

    def state(self) -> dict:
        handled = {t: v for t, v in self.handled.items() if t in self.tracker.threads}
        return {"version": 1, "since": self.since, "tracker": self.tracker.to_json(), "pending": self.pending,
                "handled": handled, "events": self.events[-200:]}

    def save(self) -> None:
        save_state(self.paths, self.state())

    def _event(self, tid: str | None, msg: str, level: int = logging.INFO) -> None:
        title = self.pending.get(tid, {}).get("title") if tid else None
        log.log(level, "%s%s", f"[{title or tid[:13]}] " if tid else "", msg)
        self.events.append({"ts": self.deps.now(), "thread": tid, "title": title, "msg": msg})

    def _notify(self, title: str, msg: str) -> None:
        if self.cfg.notify and not self.cfg.dry_run:
            try:
                self.deps.notify(title, msg)
            except Exception as e:  # notifications are best-effort
                log.debug("notification failed: %s", e)

    # ---- main step

    def tick(self) -> None:
        now = self.deps.now()
        self.tracker.scan(self.paths.sessions, self.cfg.max_age_days * 86400, now)
        self._apply_cancels()
        self._discover(now)
        for tid in list(self.pending):
            self._advance(tid, now)
        self._caffeinate(bool(self.pending))

    def seconds_until_due(self) -> float:
        now = self.deps.now()
        dues = [p["due"] - now for p in self.pending.values() if p["state"] == "waiting"]
        dues += [p["last_wake"] + self.cfg.wake_timeout - now for p in self.pending.values()
                 if p["state"] == "dispatched"]
        return max(1.0, min([self.cfg.poll] + dues))

    # ---- discovery

    def _eligible(self, tid: str, th: dict) -> tuple[bool, str]:
        row = thread_row(self.paths, tid) or {}
        if th.get("subagent") or row.get("thread_source") == "subagent":
            return False, "sub-agent thread (its parent thread gets resumed instead)"
        originator = th.get("originator") or row.get("originator")
        if not self.cfg.all_sources and originator != DESKTOP_ORIGINATOR:
            return False, f"not a Codex app thread (originator: {originator})"
        if row.get("archived"):
            return False, "thread is archived"
        return True, ""

    def _discover(self, now: float) -> None:
        for tid, th in self.tracker.threads.items():
            last = th.get("last") or {}
            if last.get("kind") != "limit":
                continue
            turn, ts = last.get("turn_id"), last.get("ts") or 0
            prev = self.pending.get(tid)
            if self.handled.get(tid) == turn or (prev and prev["hit_turn"] == turn):
                continue
            if ts < self.since or ts < now - self.cfg.max_age_days * 86400:
                self.handled[tid] = turn  # happened before the watcher was watching
                continue
            ok, why = self._eligible(tid, th)
            if not ok:
                self.handled[tid] = turn
                log.debug("ignoring limit hit on %s: %s", tid, why)
                continue
            attempts = prev["attempts"] + 1 if prev and prev["state"] == "dispatched" else 1
            title = thread_title(self.paths, tid)
            reset, source = reset_for_hit(ts, last.get("message"), self.tracker.hot)
            if reset is None:
                reset, source = ts + FALLBACK_WAIT, "fallback guess (server is re-checked before resuming)"
            self.pending[tid] = {"title": title, "hit_turn": turn, "hit_ts": ts, "reset": reset,
                                 "reset_source": source, "due": reset + self.cfg.buffer, "state": "waiting",
                                 "attempts": attempts, "checks": 0, "errors": 0, "wakes": 0,
                                 "dispatched_at": None, "last_wake": None}
            if attempts > self.cfg.max_attempts:
                self._give_up(tid, f"hit the limit again after {attempts - 1} automatic resumes")
                continue
            due = self.pending[tid]["due"]
            again = " again" if attempts > 1 else ""
            self._event(tid, f"hit the usage limit{again}; reset {fmt_ts(reset)} ({source}); "
                             f"will continue at {fmt_ts(due)}")
            self._notify("Codex hit its usage limit",
                         f"“{title}” will continue automatically at {fmt_clock(due)}.")

    # ---- progression of one pending resume

    def _advance(self, tid: str, now: float) -> None:
        p = self.pending[tid]
        th = self.tracker.threads.get(tid, {})
        last = th.get("last") or {}
        if p["state"] == "waiting":
            if last.get("turn_id") != p["hit_turn"]:
                self._event(tid, "was continued by you before the reset; nothing to do")
                self._finish(tid)
                return
            if now < p["due"]:
                return
            row = thread_row(self.paths, tid) or {}
            if row.get("archived"):
                self._event(tid, "was archived while waiting; skipping")
                self._finish(tid)
                return
            allowed, next_due = self._preflight(now)
            if allowed is False:
                p["checks"] += 1
                p["due"] = next_due
                self._event(tid, f"Codex says usage is still blocked; checking again at {fmt_ts(next_due)}")
                return
            try:
                self._dispatch(tid, th, p, now)
            except DispatchError as e:
                p["errors"] += 1
                if p["errors"] >= 5:
                    self._give_up(tid, f"could not queue the message: {e}")
                else:
                    p["due"] = now + 120
                    self._event(tid, f"resume failed ({e}); retrying in 2 minutes", logging.WARNING)
        elif p["state"] == "dispatched":
            started = (last.get("ts") or 0) >= p["dispatched_at"] - 2 and last.get("turn_id") != p["hit_turn"]
            if started and last.get("kind") != "limit":
                self._event(tid, "continued: the Codex app started a new turn"
                                 + (f" (trigger: {last['trigger']})" if last.get("trigger") else ""))
                self._notify("Codex continued", f"“{p['title']}” is running again.")
                self._finish(tid)
            elif now - p["last_wake"] >= self.cfg.wake_timeout:
                if p["wakes"] < self.cfg.max_wakes:
                    self._wake(tid)
                    p["wakes"] += 1
                    p["last_wake"] = now
                    self._event(tid, f"no new turn yet; woke the thread again ({p['wakes']}/{self.cfg.max_wakes})")
                else:
                    self._give_up(tid, "the Codex app did not start the queued message. Open the thread and "
                                       "press Send on the queued message")

    def _preflight(self, now: float) -> tuple[bool | None, float | None]:
        info = self.deps.probe()
        if info is None:
            log.warning("could not ask Codex for live limits; going by the reset time")
            return None, None
        if info.get("allowed") is True:
            return True, None
        blocked = [w for w in info.get("windows", []) if (w.get("used") or 0) >= 100 and w.get("resets_at")]
        if info.get("allowed") is False or blocked:
            nxt = max(float(w["resets_at"]) for w in blocked) + self.cfg.buffer if blocked else now + 300
            return False, nxt if nxt > now + 30 else now + 300
        return None, None

    def _dispatch(self, tid: str, th: dict, p: dict, now: float) -> None:
        if self.cfg.dry_run:
            self._event(tid, f"DRY RUN: would queue “{self.cfg.message}” and open codex://threads/wake/{tid}")
            self._finish(tid)
            return
        if not self.deps.codex_bin:
            raise DispatchError("codex CLI not found")
        queued = queued_count(self.paths, tid)
        if queued:
            self._event(tid, f"{queued} follow-up(s) already queued; waking the thread to run them")
        else:
            cwd = th.get("cwd") if th.get("cwd") and os.path.isdir(th["cwd"]) else HOME
            try:
                r = self.deps.run([self.deps.codex_bin, "queue", "--thread", tid, "--message", self.cfg.message],
                                  timeout=120, cwd=cwd)
            except (OSError, subprocess.TimeoutExpired) as e:
                raise DispatchError(str(e)) from e
            if r.returncode != 0:
                detail = (r.stderr or "").strip() or (r.stdout or "").strip() or f"exit {r.returncode}"
                raise DispatchError(detail.splitlines()[-1])
        self._wake(tid)
        p.update(state="dispatched", dispatched_at=now, last_wake=now, wakes=1)
        self._event(tid, "queued the continue message and woke the thread in the Codex app")

    def _wake(self, tid: str) -> None:
        try:
            self.deps.run([self.deps.open_bin, "-g", f"codex://threads/wake/{tid}"], timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("could not open the wake link: %s", e)

    def _finish(self, tid: str) -> None:
        p = self.pending.pop(tid, None)
        if p:
            self.handled[tid] = p["hit_turn"]

    def _give_up(self, tid: str, why: str) -> None:
        title = self.pending.get(tid, {}).get("title", tid[:13])
        self._event(tid, f"giving up: {why}", logging.WARNING)
        self._notify("Codex auto-resume needs you", f"“{title}”: {why}.")
        self._finish(tid)

    def _apply_cancels(self) -> None:
        if not os.path.isdir(self.paths.cancel_dir):
            return
        for name in os.listdir(self.paths.cancel_dir):
            targets = list(self.pending) if name == "ALL" else [name]
            for tid in targets:
                if tid in self.pending:
                    self._event(tid, "cancelled by you")
                    self._finish(tid)
            try:
                os.remove(os.path.join(self.paths.cancel_dir, name))
            except OSError:
                pass

    def _caffeinate(self, want: bool) -> None:
        want = want and self.cfg.caffeinate and not self.cfg.dry_run
        alive = self._caff is not None and self._caff.poll() is None
        if want and not alive:
            try:
                self._caff = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())])
                log.info("keeping the Mac awake (caffeinate) until pending resumes finish")
            except OSError as e:
                log.warning("caffeinate unavailable: %s", e)
        elif not want and alive:
            self._caff.terminate()
            self._caff = None
            log.info("released the keep-awake")

    def shutdown(self) -> None:
        self._caffeinate(False)
        self.save()


# --------------------------------------------------------------------------- commands


def _config_from(args) -> Config:
    return Config(poll=args.poll, buffer=args.buffer, message=args.message, all_sources=args.all_sources,
                  dry_run=args.dry_run, notify=not args.no_notify, caffeinate=not args.no_caffeinate,
                  catch_up_hours=args.catch_up_hours, max_attempts=args.max_attempts)


def cmd_run(args) -> int:
    paths = Paths()
    os.makedirs(paths.app_dir, exist_ok=True)
    lock = open(paths.lock_file, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.error("another codex-autoresume watcher is already running (see `codex-autoresume status`)")
        return 1
    codex = find_codex()
    if not codex:
        log.error("Codex CLI not found. Is the Codex (ChatGPT) desktop app installed?")
        return 2
    if not os.path.isdir(paths.sessions):
        log.error("no Codex sessions directory at %s", paths.sessions)
        return 2
    watcher = Watcher(_config_from(args), paths, Deps(codex))
    stop = {"flag": False}

    def _stop(*_):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("codex-autoresume %s watching %s (codex: %s)%s", VERSION, paths.sessions, codex,
             " [dry run]" if args.dry_run else "")
    try:
        while not stop["flag"]:
            try:
                watcher.tick()
                watcher.save()
            except Exception:
                log.exception("watch cycle failed")
            end = time.time() + watcher.seconds_until_due()
            while not stop["flag"] and time.time() < end:
                time.sleep(min(1.0, max(0.05, end - time.time())))
    finally:
        watcher.shutdown()
        log.info("stopped")
    return 0


def cmd_scan(args) -> int:
    """Replay history: every usage-limit hit, when this tool would have resumed it, and what happened."""
    paths = Paths()
    now = time.time()
    tr = Tracker(keep_history=True)
    tr.scan(paths.sessions, args.days * 86400, now)
    cfg = Config(all_sources=args.all_sources)
    w = Watcher(cfg, paths, Deps(None), state={})
    found = skipped = 0
    lines = []
    for tid, hist in tr.history.items():
        th = tr.threads.get(tid, {})
        for i, ev in enumerate(hist):
            if ev.get("kind") != "limit" or (ev.get("ts") or 0) < now - args.days * 86400:
                continue
            ok, why = w._eligible(tid, th)
            if not ok:
                skipped += 1
                continue
            found += 1
            reset, source = reset_for_hit(ev["ts"], ev.get("message"), tr.hot)
            would = (reset or ev["ts"] + FALLBACK_WAIT) + args.buffer
            nxt = next((e for e in hist[i + 1:] if e.get("kind") == "started"), None)
            lines.append(f"\n  “{thread_title(paths, tid)}”  ({tid})")
            lines.append(f"    hit the limit   {fmt_ts(ev['ts'], True)}")
            hint = re.search(r"try again (?:at|in) [^.]*", ev.get("message") or "")
            lines.append(f"    limit reset     {fmt_ts(reset, True)}   from {source}"
                         + (f"; message: “{hint.group(0)}”" if hint else ""))
            lines.append(f"    would continue  {fmt_ts(would, True)}")
            if nxt:
                lost = nxt["ts"] - would
                who = f"by {nxt.get('trigger')}" if nxt.get("trigger") else ""
                verdict = (f"{fmt_delta(lost)} later than auto-resume" if lost > 0
                           else "before auto-resume would have")
                lines.append(f"    actually        {fmt_ts(nxt['ts'], True)}   resumed {who}, {verdict}")
            else:
                lines.append("    actually        never resumed")
    print(f"Usage-limit hits in the last {args.days:g} days: {found} on Codex app threads"
          f" ({skipped} on sub-agent/other threads, which are skipped)")
    print("\n".join(lines) if lines else "\n  none")
    return 0


def _agent_status(paths: Paths) -> str:
    if not os.path.exists(paths.plist):
        return "not installed (run `codex-autoresume install`)"
    r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True)
    if r.returncode != 0:
        return "installed but not loaded"
    pid = re.search(r"\bpid = (\d+)", r.stdout)
    return f"running (pid {pid.group(1)})" if pid else "loaded, not running"


def _describe_limits(info: dict | None) -> str:
    if info is None:
        return "unavailable (could not reach Codex)"
    names = {300: "5-hour", 10080: "weekly"}
    parts = []
    for w in info["windows"]:
        label = names.get(w.get("minutes"), f"{w.get('minutes')}-min")
        if w.get("limit_id") not in (None, "codex"):
            label = f"{w['limit_id']} {label}"
        reset = f", resets {fmt_clock(w['resets_at'])}" if w.get("resets_at") else ""
        parts.append(f"{label} {w.get('used')}%{reset}")
    allowed = {True: "yes", False: "NO", None: "unknown"}[info.get("allowed")]
    return "; ".join(parts) + f"; usage allowed: {allowed}"


def cmd_status(args) -> int:
    paths = Paths()
    st = load_state(paths)
    codex = find_codex()
    print(f"codex-autoresume {VERSION}")
    print(f"  background agent  {_agent_status(paths)}")
    print(f"  codex CLI         {codex or 'NOT FOUND'}")
    if codex and not args.no_probe:
        print(f"  live limits       {_describe_limits(probe_rate_limits(codex))}")
    pending = st.get("pending", {})
    print(f"  pending resumes   {len(pending) or 'none'}")
    for tid, p in pending.items():
        when = f"continues at {fmt_ts(p['due'], True)}" if p["state"] == "waiting" else "dispatched, waiting for the app"
        print(f"    - “{p['title']}” ({tid}): {when}")
    events = st.get("events", [])[-args.events:]
    if events:
        print("  recent activity")
        for e in events:
            who = f"“{e['title']}” " if e.get("title") else ""
            print(f"    {fmt_ts(e['ts'], True)}  {who}{e['msg']}")
    print(f"  log               {paths.log_file}")
    return 0


def cmd_resume(args) -> int:
    """Queue a message on one thread and wake it right now (no limit check), then confirm it ran."""
    paths = Paths()
    codex = find_codex()
    if not codex:
        print("Codex CLI not found", file=sys.stderr)
        return 2
    tr = Tracker()
    tr.scan(paths.sessions, 3650 * 86400, time.time())
    th = tr.threads.get(args.thread)
    if not th:
        print(f"no session log found for thread {args.thread}", file=sys.stderr)
        return 2
    cfg = Config(message=args.message, notify=False, caffeinate=False)
    deps = Deps(codex)
    w = Watcher(cfg, paths, deps, state={"tracker": tr.to_json()})
    p = {"title": thread_title(paths, args.thread), "hit_turn": (th.get("last") or {}).get("turn_id"),
         "state": "waiting", "attempts": 1, "checks": 0, "errors": 0, "wakes": 0}
    w.pending[args.thread] = p
    started = deps.now()
    try:
        w._dispatch(args.thread, th, p, started)
    except DispatchError as e:
        print(f"failed: {e}", file=sys.stderr)
        return 1
    if args.no_wait:
        return 0
    deadline = started + 120
    while time.time() < deadline:
        time.sleep(2)
        w.tick()
        if args.thread not in w.pending:
            return 0
    print("the Codex app did not start a new turn within 2 minutes", file=sys.stderr)
    return 1


def cmd_selftest_live(args) -> int:
    """End-to-end check against the real Codex app: fake a limit hit on THREAD (in memory only;
    Codex's files are never written), then let the real watcher wait, ask the server, queue, wake,
    and confirm the new turn from the real session log."""
    paths = Paths(app_dir=tempfile.mkdtemp(prefix="codex-autoresume-selftest-"))
    codex = find_codex()
    if not codex:
        print("Codex CLI not found", file=sys.stderr)
        return 2
    cfg = Config(poll=2, buffer=args.buffer, message=args.message, all_sources=True, notify=False,
                 caffeinate=False, wake_timeout=45)
    deps = Deps(codex)
    w = Watcher(cfg, paths, deps, state={"since": time.time() - 5})
    w.tracker.scan(paths.sessions, 3650 * 86400, time.time())
    th = w.tracker.threads.get(args.thread)
    if not th:
        print(f"no session log found for thread {args.thread}", file=sys.stderr)
        return 2
    now = time.time()
    reset = now + args.reset_in
    th["last"] = {"kind": "limit", "ts": now, "turn_id": f"selftest-{uuid.uuid4()}",
                  "message": "You've hit your usage limit (simulated). try again at "
                             + dt.datetime.fromtimestamp(reset).strftime("%I:%M %p").lstrip("0") + "."}
    w.tracker.hot.append({"ts": now, "limit_id": "codex", "name": "primary", "resets_at": reset})
    deadline = now + args.reset_in + args.buffer + 4 * cfg.wake_timeout
    while time.time() < deadline:
        w.tick()
        if args.thread in w.handled and args.thread not in w.pending:
            ok = any("continued:" in e["msg"] for e in w.events if e["thread"] == args.thread)
            print("SELFTEST PASSED" if ok else "SELFTEST FAILED")
            return 0 if ok else 1
        time.sleep(1)
    print("SELFTEST FAILED: timed out")
    return 1


def cmd_cancel(args) -> int:
    paths = Paths()
    os.makedirs(paths.cancel_dir, exist_ok=True)
    name = "ALL" if args.all or not args.thread else args.thread
    open(os.path.join(paths.cancel_dir, name), "w").close()
    print(f"cancel request written for {'all pending resumes' if name == 'ALL' else name}; "
          "the watcher picks it up within one poll")
    return 0


def _python_for_agent() -> str:
    sys_py = "/usr/bin/python3"
    if os.access(sys_py, os.X_OK):
        r = subprocess.run([sys_py, "-c", "import sys; print(sys.version_info >= (3, 9))"],
                           capture_output=True, text=True)
        if r.stdout.strip() == "True":
            return sys_py
    return sys.executable


def cmd_install(args) -> int:
    paths = Paths()
    if not find_codex():
        print("Codex CLI not found. Install the Codex (ChatGPT) desktop app first.", file=sys.stderr)
        return 2
    os.makedirs(paths.app_dir, exist_ok=True)
    dst = os.path.join(paths.app_dir, "codex_autoresume.py")
    if os.path.abspath(__file__) != os.path.abspath(dst):
        shutil.copy2(os.path.abspath(__file__), dst)
    os.chmod(dst, 0o755)
    run_args = ["run", "--buffer", str(args.buffer), "--poll", str(args.poll), "--max-attempts", str(args.max_attempts)]
    if args.message:
        run_args += ["--message", args.message]
    for flag in ("all_sources", "no_notify", "no_caffeinate", "dry_run"):
        if getattr(args, flag):
            run_args.append("--" + flag.replace("_", "-"))
    plist = {
        "Label": LABEL,
        "ProgramArguments": [_python_for_agent(), dst] + run_args,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "StandardOutPath": paths.log_file,
        "StandardErrorPath": paths.log_file,
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONUNBUFFERED": "1"},
    }
    os.makedirs(os.path.dirname(paths.plist), exist_ok=True)
    os.makedirs(os.path.dirname(paths.log_file), exist_ok=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    with open(paths.plist, "wb") as f:
        plistlib.dump(plist, f)
    r = subprocess.run(["launchctl", "bootstrap", domain, paths.plist], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"launchctl bootstrap failed: {r.stderr.strip()}", file=sys.stderr)
        return 1
    link_dir = os.path.expanduser("~/.local/bin")
    linked = ""
    if os.path.isdir(link_dir):
        link = os.path.join(link_dir, "codex-autoresume")
        if os.path.islink(link) or not os.path.exists(link):
            if os.path.islink(link):
                os.remove(link)
            os.symlink(dst, link)
            linked = f"\n  command      {link}"
    print(f"installed and started.\n  script       {dst}\n  agent        {paths.plist}\n"
          f"  log          {paths.log_file}{linked}")
    return 0


def cmd_uninstall(args) -> int:
    paths = Paths()
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    for p in (paths.plist, os.path.expanduser("~/.local/bin/codex-autoresume")):
        if os.path.islink(p) or os.path.exists(p):
            os.remove(p)
    if args.purge and os.path.isdir(paths.app_dir):
        shutil.rmtree(paths.app_dir)
    print("uninstalled" + (" and removed its state" if args.purge else ""))
    return 0


def cmd_doctor(args) -> int:
    paths = Paths()
    ok = True

    def check(cond: bool, good: str, bad: str) -> None:
        nonlocal ok
        ok &= bool(cond)
        print(("  ok    " if cond else "  FAIL  ") + (good if cond else bad))

    codex = find_codex()
    ver = subprocess.run([codex, "--version"], capture_output=True, text=True).stdout.strip() if codex else ""
    check(bool(codex), f"codex CLI: {codex} ({ver})", "codex CLI not found (install the Codex desktop app)")
    if codex:
        h = subprocess.run([codex, "queue", "--help"], capture_output=True, text=True).stdout
        check("--thread" in h and "--message" in h, "`codex queue` is available",
              "`codex queue` missing: this Codex version cannot queue messages")
    n = sum(len(f) for _, _, f in os.walk(paths.sessions)) if os.path.isdir(paths.sessions) else 0
    check(n > 0, f"session logs: {paths.sessions} ({n} files)", f"no session logs in {paths.sessions}")
    q = ro_query(paths.db("queue"), "SELECT COUNT(*) AS n FROM queued_items")
    check(q is not None, f"queue database readable: {paths.db('queue')}", "queue database missing/unreadable")
    s = ro_query(paths.db("state"), "SELECT COUNT(*) AS n FROM threads")
    check(s is not None, f"thread database readable: {paths.db('state')}", "thread database missing/unreadable")
    if codex:
        app = codex.split("/Contents/")[0] if "/Contents/" in codex else None
        schemes = []
        if app and os.path.exists(os.path.join(app, "Contents", "Info.plist")):
            with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
                for t in plistlib.load(f).get("CFBundleURLTypes", []):
                    schemes += t.get("CFBundleURLSchemes", [])
        check("codex" in schemes, f"desktop app registers codex:// ({app})", "desktop app does not register codex://")
        info = probe_rate_limits(codex)
        check(info is not None, f"live limits: {_describe_limits(info)}", "could not read live limits from Codex")
    print(f"  info  background agent: {_agent_status(paths)}")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="codex-autoresume", description=__doc__.split("\n\n")[0].strip())
    ap.add_argument("--version", action="version", version=VERSION)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def run_opts(p):
        p.add_argument("--message", help=f"message sent to the thread (default: {DEFAULT_MESSAGE!r})")
        p.add_argument("--buffer", type=float, default=60, help="seconds to wait past the reset (default 60)")
        p.add_argument("--poll", type=float, default=15, help="seconds between log checks (default 15)")
        p.add_argument("--max-attempts", type=int, default=6,
                       help="give up after this many consecutive limit hits on one thread (default 6)")
        p.add_argument("--all-sources", action="store_true",
                       help="also resume threads not started in the Codex app (CLI, exec, IDE)")
        p.add_argument("--no-notify", action="store_true", help="no macOS notifications")
        p.add_argument("--no-caffeinate", action="store_true", help="let the Mac idle-sleep while waiting")
        p.add_argument("--dry-run", action="store_true", help="detect and schedule, but never queue or wake")

    p = sub.add_parser("run", help="watch in the foreground (what the background agent runs)")
    run_opts(p)
    p.add_argument("--catch-up-hours", type=float, default=0,
                   help="on first start, also handle limit hits from the last N hours (default 0)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("install", help="install and start the background agent (LaunchAgent)")
    run_opts(p)
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("uninstall", help="stop and remove the background agent")
    p.add_argument("--purge", action="store_true", help="also delete saved state")
    p.set_defaults(func=cmd_uninstall)

    p = sub.add_parser("status", help="agent state, live limits, pending resumes, recent activity")
    p.add_argument("--no-probe", action="store_true", help="skip asking Codex for live limits")
    p.add_argument("--events", type=int, default=10)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("scan", help="replay your history: past limit hits and when they would have resumed")
    p.add_argument("--days", type=float, default=14)
    p.add_argument("--buffer", type=float, default=60)
    p.add_argument("--all-sources", action="store_true")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("resume", help="queue a message on a thread and wake it now")
    p.add_argument("thread")
    p.add_argument("--message")
    p.add_argument("--no-wait", action="store_true", help="do not wait to confirm the new turn")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("cancel", help="cancel a pending resume (or all)")
    p.add_argument("thread", nargs="?")
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_cancel)

    p = sub.add_parser("doctor", help="check that everything this tool relies on is present")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("selftest-live", help="end-to-end test on a real thread with a simulated limit hit")
    p.add_argument("thread")
    p.add_argument("--reset-in", type=float, default=15)
    p.add_argument("--buffer", type=float, default=3)
    p.add_argument("--message")
    p.set_defaults(func=cmd_selftest_live)
    return ap


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
