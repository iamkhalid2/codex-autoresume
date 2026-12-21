"""Tests for codex_autoresume. Fixture lines mirror the real Codex rollout format (codex-cli 0.179)."""
import datetime as dt
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("codex_autoresume", os.path.join(HERE, "..", "codex_autoresume.py"))
car = importlib.util.module_from_spec(spec)
spec.loader.exec_module(car)

PARENT = "0a1b2c3d-1111-4aaa-8bbb-000000000001"
CHILD = "0a1b2c3d-2222-4aaa-8bbb-000000000002"
ROOT_TURN = "0a1b2c3d-3333-4aaa-8bbb-000000000003"
CHILD_TURN = "0a1b2c3d-4444-4aaa-8bbb-000000000004"


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def clock(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%I:%M %p").lstrip("0")


def line(ts, typ, payload):
    return json.dumps({"timestamp": iso(ts), "type": typ, "payload": payload}) + "\n"


def meta(ts, tid, originator="Codex Desktop", subagent_of=None):
    p = {"id": tid, "session_id": tid, "originator": originator, "cwd": "/tmp",
         "thread_source": "subagent" if subagent_of else "user",
         "source": {"subagent": {"thread_spawn": {"parent_thread_id": subagent_of}}} if subagent_of else "vscode"}
    return line(ts, "session_meta", p)


def started(ts, turn, root=None, trigger="composer"):
    return line(ts, "event_msg", {"type": "task_started", "turn_id": turn, "root_turn_id": root or turn,
                                  "turn_attribution": {"turn_trigger": trigger}})


def tokens(ts, primary, reset, secondary=20.0):
    return line(ts, "event_msg", {"type": "token_count", "rate_limits": {
        "limit_id": "codex", "primary": {"used_percent": primary, "window_minutes": 300, "resets_at": reset},
        "secondary": {"used_percent": secondary, "window_minutes": 10080, "resets_at": reset + 400000}}})


def limit_hit(ts, turn, reset_text, root=None):
    return line(ts, "event_msg", {"type": "task_complete", "turn_id": turn, "root_turn_id": root or turn,
                                  "last_agent_message": None, "error": {
                                      "message": "You\u2019ve hit your usage limit. Upgrade to Pro, visit "
                                                 f"https://chatgpt.com/settings/usage or try again at {reset_text}.",
                                      "codex_error_info": "usage_limit_exceeded"}})


def done(ts, turn):
    return line(ts, "event_msg", {"type": "task_complete", "turn_id": turn, "root_turn_id": turn,
                                  "last_agent_message": "ok"})


class FakeDeps:
    def __init__(self, now):
        self.t = now
        self.codex_bin = "/fake/codex"
        self.open_bin = "/usr/bin/open"
        self.calls, self.notes = [], []
        self.limits = {"allowed": True, "windows": []}

    def now(self):
        return self.t

    def probe(self):
        return self.limits

    def run(self, argv, **kw):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "Queued message x for thread y.", "")

    def notify(self, title, msg):
        self.notes.append((title, msg))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.join(self.tmp, "codex")
        self.day = os.path.join(self.home, "sessions", "2026", "12", "21")
        os.makedirs(self.day)
        self.paths = car.Paths(codex_home=self.home, app_dir=os.path.join(self.tmp, "app"))
        db = sqlite3.connect(os.path.join(self.home, "state_5.sqlite"))
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, name TEXT, archived INTEGER DEFAULT 0,"
                   " thread_source TEXT, originator TEXT)")
        db.execute("INSERT INTO threads VALUES (?, 'refactor the auth module', 'Refactor auth module', 0, 'user',"
                   " 'Codex Desktop')", (PARENT,))
        db.commit(); db.close()
        q = sqlite3.connect(os.path.join(self.home, "queue_1.sqlite"))
        q.execute("CREATE TABLE queued_items (id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT,"
                  " queue_order INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)")
        q.commit(); q.close()
        self.t0 = float(int(time.time()) - 4 * 3600)          # the turn started 4h ago
        self.hit = self.t0 + 720                                # it hit the limit 12 min later
        self.reset = self.hit + 3 * 3600 + 13 * 60 + 42         # ~3h later, with seconds
        self.parent_file = os.path.join(self.day, f"rollout-2026-12-21T01-00-00-{PARENT}.jsonl")
        self.child_file = os.path.join(self.day, f"rollout-2026-12-21T01-01-00-{CHILD}.jsonl")

    def write(self, path, *lines, mode="a"):
        with open(path, mode) as f:
            f.writelines(lines)

    def real_shaped_hit(self):
        """Real-world shape: the sub-agent reports 100%, the parent's last snapshot says 85%."""
        self.write(self.parent_file, meta(self.t0, PARENT), started(self.t0, ROOT_TURN),
                   tokens(self.t0 + 600, 85.0, self.reset))
        self.write(self.child_file, meta(self.t0 + 60, CHILD, subagent_of=PARENT),
                   started(self.t0 + 65, CHILD_TURN, root=ROOT_TURN),
                   tokens(self.hit - 65, 100.0, self.reset),
                   limit_hit(self.hit - 64, CHILD_TURN, clock(self.reset), root=ROOT_TURN))
        self.write(self.parent_file, tokens(self.hit - 1, 85.0, self.reset),
                   limit_hit(self.hit, ROOT_TURN, clock(self.reset)))

    def watcher(self, deps=None, **cfg):
        cfg.setdefault("caffeinate", False)
        self.deps = deps or FakeDeps(self.hit + 30)
        state = {"since": self.t0 - 60}
        return car.Watcher(car.Config(**cfg), self.paths, self.deps, state=state)


class TestMessageParsing(unittest.TestCase):
    def test_clock_time_same_day_is_end_of_minute(self):
        hit = dt.datetime(2026, 12, 21, 1, 53, 17).timestamp()
        got = car.reset_from_message("…or try again at 5:06 AM.", hit)
        self.assertEqual(got, dt.datetime(2026, 12, 21, 5, 6, 59).timestamp())

    def test_clock_time_rolls_to_next_day(self):
        hit = dt.datetime(2026, 12, 21, 23, 50, 0).timestamp()
        got = car.reset_from_message("try again at 1:10 AM.", hit)
        self.assertEqual(got, dt.datetime(2026, 12, 22, 1, 10, 59).timestamp())

    def test_pm_and_date_form_for_weekly_limit(self):
        hit = dt.datetime(2026, 12, 21, 9, 0, 0).timestamp()
        self.assertEqual(car.reset_from_message("try again at 1:24 PM.", hit),
                         dt.datetime(2026, 12, 21, 13, 24, 59).timestamp())
        self.assertEqual(car.reset_from_message("try again at Dec 27th, 2026 1:04 PM.", hit),
                         dt.datetime(2026, 12, 27, 13, 4, 59).timestamp())

    def test_relative_form(self):
        self.assertEqual(car.reset_from_message("Try again in 2 hours 5 minutes.", 1000.0), 1000.0 + 7500)
        self.assertEqual(car.reset_from_message("try again in 3 days 4 hours", 0.0), 3 * 86400 + 4 * 3600)

    def test_no_time(self):
        self.assertIsNone(car.reset_from_message("You've hit your usage limit. Upgrade to Plus.", 0.0))

    def test_snapshot_precision_unless_message_points_later(self):
        hit = dt.datetime(2026, 12, 21, 1, 53, 17).timestamp()
        exact = dt.datetime(2026, 12, 21, 5, 6, 42).timestamp()
        hot = [{"ts": hit - 60, "limit_id": "codex", "name": "primary", "resets_at": exact}]
        # Same minute: keep the snapshot's exact second, not the message's end-of-minute.
        self.assertEqual(car.reset_for_hit(hit, "try again at 5:06 AM.", hot)[0], exact)
        # Message much later (weekly window binds): the message wins.
        self.assertEqual(car.reset_for_hit(hit, "try again in 2 days", hot)[0], hit + 2 * 86400)
        self.assertEqual(car.reset_for_hit(hit, "nothing", hot), (exact, "rate-limit snapshot"))
        stale = [{"ts": hit - 5000, "limit_id": "codex", "name": "primary", "resets_at": hit + 100}]
        self.assertEqual(car.reset_for_hit(hit, "nothing", stale), (None, "unknown"))

    def test_timestamps(self):
        self.assertEqual(car.parse_ts("1970-01-01T00:00:10.500Z"), 10.5)
        self.assertEqual(car.parse_ts("1970-01-01T01:00:10+01:00"), 10.0)
        self.assertIsNone(car.parse_ts("garbage"))


class TestWatcher(Base):
    def test_detects_parent_only_with_exact_reset(self):
        self.real_shaped_hit()
        w = self.watcher()
        w.tick()
        self.assertEqual(list(w.pending), [PARENT])          # the sub-agent is not resumed on its own
        p = w.pending[PARENT]
        self.assertEqual(p["reset"], float(self.reset))       # from the sub-agent's 100% snapshot
        self.assertEqual(p["due"], self.reset + 60)
        self.assertEqual(p["title"], "Refactor auth module")
        self.assertEqual(self.deps.calls, [])
        self.assertIn("will continue automatically", self.deps.notes[0][1])

    def test_full_cycle_wait_check_queue_wake_confirm(self):
        self.real_shaped_hit()
        w = self.watcher()
        w.tick()
        self.deps.t = self.reset + 30                         # reset passed, buffer not yet
        w.tick()
        self.assertEqual(self.deps.calls, [])
        self.deps.t = self.reset + 61
        self.deps.limits = {"allowed": False, "windows": [
            {"name": "primary", "used": 100, "resets_at": self.reset + 300}]}
        w.tick()                                              # server says not yet: reschedule
        self.assertEqual(self.deps.calls, [])
        self.assertEqual(w.pending[PARENT]["due"], self.reset + 360)
        self.deps.t = self.reset + 361
        self.deps.limits = {"allowed": True, "windows": []}
        w.tick()
        self.assertEqual(self.deps.calls, [
            ["/fake/codex", "queue", "--thread", PARENT, "--message", car.DEFAULT_MESSAGE],
            ["/usr/bin/open", "-g", f"codex://threads/wake/{PARENT}"]])
        self.assertEqual(w.pending[PARENT]["state"], "dispatched")
        self.write(self.parent_file, started(self.deps.t + 3, "new-turn", trigger="queue"))
        self.deps.t += 10
        w.tick()
        self.assertEqual(w.pending, {})
        self.assertEqual(w.handled[PARENT], ROOT_TURN)
        self.assertTrue(any(t == "Codex continued" for t, _ in self.deps.notes))
        w.tick()                                              # nothing is re-triggered afterwards
        self.assertEqual(len(self.deps.calls), 2)

    def test_user_continues_before_reset(self):
        self.real_shaped_hit()
        w = self.watcher()
        w.tick()
        self.write(self.parent_file, started(self.hit + 600, "manual-turn", trigger="remote_android"))
        self.deps.t = self.reset + 120
        w.tick()
        self.assertEqual(w.pending, {})
        self.assertEqual(self.deps.calls, [])

    def test_rehit_after_resume_is_rescheduled_then_capped(self):
        self.real_shaped_hit()
        w = self.watcher(max_attempts=2)
        w.tick()
        for attempt in (1, 2, 3):
            p = w.pending[PARENT]
            self.assertEqual(p["attempts"], attempt)
            self.deps.t = p["due"] + 1
            w.tick()
            self.assertEqual(w.pending[PARENT]["state"], "dispatched")
            turn = f"retry-{attempt}"
            r = self.deps.t + 3600
            self.write(self.parent_file, started(self.deps.t + 2, turn, trigger="queue"),
                       tokens(self.deps.t + 5, 100.0, r), limit_hit(self.deps.t + 6, turn, clock(r)))
            self.deps.t += 10
            w.tick()
            if attempt == 2:
                break
        self.assertEqual(w.pending, {})                       # third consecutive hit: gave up
        self.assertTrue(any("needs you" in t for t, _ in self.deps.notes))

    def test_existing_queue_items_are_woken_not_duplicated(self):
        self.real_shaped_hit()
        q = sqlite3.connect(os.path.join(self.home, "queue_1.sqlite"))
        q.execute("INSERT INTO queued_items VALUES ('q1', ?, '{}', 0, 0, 0)", (PARENT,))
        q.commit(); q.close()
        w = self.watcher()
        w.tick()
        self.deps.t = self.reset + 61
        w.tick()
        self.assertEqual(self.deps.calls, [["/usr/bin/open", "-g", f"codex://threads/wake/{PARENT}"]])

    def test_rewake_then_give_up(self):
        self.real_shaped_hit()
        w = self.watcher(wake_timeout=90, max_wakes=3)
        w.tick()
        self.deps.t = self.reset + 61
        w.tick()
        for _ in range(2):
            self.deps.t += 91
            w.tick()
        wakes = [c for c in self.deps.calls if c[0] == "/usr/bin/open"]
        self.assertEqual(len(wakes), 3)
        self.deps.t += 91
        w.tick()
        self.assertEqual(w.pending, {})
        self.assertTrue(any("needs you" in t for t, _ in self.deps.notes))

    def test_archived_thread_is_skipped(self):
        db = sqlite3.connect(os.path.join(self.home, "state_5.sqlite"))
        db.execute("UPDATE threads SET archived = 1"); db.commit(); db.close()
        self.real_shaped_hit()
        w = self.watcher()
        w.tick()
        self.assertEqual(w.pending, {})

    def test_non_desktop_threads_need_all_sources(self):
        self.write(self.parent_file, meta(self.t0, PARENT, originator="codex_exec"), started(self.t0, ROOT_TURN),
                   tokens(self.hit - 1, 100.0, self.reset), limit_hit(self.hit, ROOT_TURN, clock(self.reset)))
        db = sqlite3.connect(os.path.join(self.home, "state_5.sqlite"))
        db.execute("UPDATE threads SET originator = 'codex_exec'"); db.commit(); db.close()
        w = self.watcher()
        w.tick()
        self.assertEqual(w.pending, {})
        w2 = self.watcher(all_sources=True)
        w2.tick()
        self.assertEqual(list(w2.pending), [PARENT])

    def test_hits_from_before_the_watcher_started_are_left_alone(self):
        self.real_shaped_hit()
        deps = FakeDeps(self.hit + 30)
        w = car.Watcher(car.Config(caffeinate=False), self.paths, deps, state={"since": self.hit + 10})
        w.tick()
        self.assertEqual(w.pending, {})

    def test_partial_lines_wait_for_the_newline(self):
        self.write(self.parent_file, meta(self.t0, PARENT), started(self.t0, ROOT_TURN))
        full = limit_hit(self.hit, ROOT_TURN, clock(self.reset))
        self.write(self.parent_file, full[:40])
        w = self.watcher()
        w.tick()
        self.assertEqual(w.pending, {})
        self.write(self.parent_file, full[40:])
        w.tick()
        self.assertEqual(list(w.pending), [PARENT])
        self.assertEqual(w.pending[PARENT]["reset_source"], "error message")

    def test_cancel(self):
        self.real_shaped_hit()
        w = self.watcher()
        w.tick()
        os.makedirs(self.paths.cancel_dir, exist_ok=True)
        open(os.path.join(self.paths.cancel_dir, PARENT), "w").close()
        w.tick()
        self.assertEqual(w.pending, {})
        self.assertFalse(os.listdir(self.paths.cancel_dir))

    def test_state_survives_restart(self):
        self.real_shaped_hit()
        w = self.watcher()
        w.tick()
        w.save()
        deps = FakeDeps(self.reset + 61)
        w2 = car.Watcher(car.Config(caffeinate=False), self.paths, deps)  # loads state.json
        w2.tick()
        self.assertEqual(deps.calls[-1], ["/usr/bin/open", "-g", f"codex://threads/wake/{PARENT}"])

    def test_dry_run_never_queues(self):
        self.real_shaped_hit()
        w = self.watcher(dry_run=True)
        w.tick()
        self.deps.t = self.reset + 61
        w.tick()
        self.assertEqual(self.deps.calls, [])
        self.assertEqual(w.pending, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
