# codex-autoresume

Automatically continues your **Codex desktop app** threads when a usage limit resets.

When a thread hits *"You've hit your usage limit … try again at 5:06 AM"*, this tool:
1. waits until the exact reset time,
2. checks with OpenAI's servers that usage is really allowed again, then
3. sends **"Continue where you left off."** into that same thread in the app.

It works with the app closed, the screen locked or you asleep.

Single file, Python standard library only, macOS.

## Why it's built this way

Everything below was read from the installed app (ChatGPT.app 26.1215, codex-cli 0.179.0) and verified live. Nothing was guessed from screen text, and nothing in Codex is patched.

| Step | Mechanism | Source of truth |
|---|---|---|
| **Detect** | A turn that dies at the limit ends with `task_complete` carrying `error.codex_error_info: "usage_limit_exceeded"` in `~/.codex/sessions/**/rollout-*.jsonl` | Real session logs from a limit hit |
| **Reset time** | The account-wide `token_count` snapshot at 100% has `resets_at` to the second. The error's "try again at" text is the fallback, rounded to the end of its minute. | Real session logs. A thread's *own* last snapshot can be stale (85% while its sub-agent showed 100%), so snapshots are taken account-wide. |
| **Confirm** | A short-lived `codex app-server` call to `account/rateLimits/read` returns `ordinaryUsageAllowed`. If it says no, the tool reschedules to the live `resetsAt`. | App-server JSON Schema (`codex app-server generate-json-schema`), which says clients *must not infer recovery from reset times* |
| **Resume** | `codex queue --thread <id> --message …` adds a follow-up to the thread's persistent queue (`queue_1.sqlite`). Then `open -g codex://threads/wake/<id>` triggers the app's own `wakeQueuedThread` route, which calls `thread/queue/list` and then `resumeThread`. | The app's JS (`app.asar`). Queueing alone does **not** dispatch, which was tested. |
| **Verify** | Watch for a new `task_started` (`turn_trigger: "queue"`). If none, re-wake up to 3 times, then notify you. | Live tests below |

Why not simulate keystrokes? They fail when the screen is locked, which is exactly when a 3 AM reset happens. The queue + wake path is what the app itself uses.

## Install

```bash
python3 codex_autoresume.py install
```

This copies the script to `~/Library/Application Support/codex-autoresume/` and starts it as a LaunchAgent (`local.codex-autoresume`) that runs at login. It adds a `codex-autoresume` command if `~/.local/bin` exists. Logs go to `~/Library/Logs/codex-autoresume.log`.

Options (they also work with `run`):

| Flag | Default | Meaning |
|---|---|---|
| `--message TEXT` | "Continue where you left off. (Your Codex usage limit has reset.)" | What gets sent to the thread |
| `--buffer SEC` | 60 | Wait this long past the reset |
| `--max-attempts N` | 6 | Give up after N consecutive limit hits on one thread |
| `--all-sources` | off | Also resume CLI, `exec` and IDE threads, not just Codex-app threads |
| `--no-notify` | off | No macOS notifications |
| `--no-caffeinate` | off | Let the Mac idle-sleep while waiting |
| `--dry-run` | off | Detect and schedule, but never send anything |

## Commands

```bash
codex-autoresume status            # agent state, live limits, pending resumes, recent activity
codex-autoresume scan              # replay your history: each past limit hit and when it would have resumed
codex-autoresume cancel [THREAD]   # cancel a pending resume (or all)
codex-autoresume resume THREAD     # send the continue message to a thread right now
codex-autoresume doctor            # check everything this tool depends on
codex-autoresume uninstall [--purge]
```

## Behaviour details

- **Which threads:** only top-level threads started in the Codex app (`originator: "Codex Desktop"`). Sub-agent threads are skipped; resuming the parent lets it pick its sub-agents back up. Archived threads are skipped.
- **If you continue it yourself first,** the pending resume is dropped.
- **If you queued follow-ups during the outage,** no extra "continue" is added. The thread is just woken so your queued messages run.
- **If it resumes too early** and hits the limit again, the new hit is picked up and rescheduled. After 6 consecutive hits it stops and notifies you.
- **Hits from before installation are ignored.** Use `run --catch-up-hours N` to include recent ones. Hits that happen while the Mac is off are caught on the next start.
- **Sleep:** while a resume is pending, `caffeinate -i -s` prevents idle sleep (system sleep is blocked only on AC power). A closed lid on battery still sleeps the Mac. The resume then fires as soon as it wakes.

## Verification

- **Real history** (`scan`): run against real session logs, it found every past limit hit with no hints. On one, the limit reset at 05:06:59, so auto-resume would have fired at 05:07:59. The thread was actually resumed by hand **3 h 16 m later**.
- **Live, against the real app:** on a throwaway thread, queue + wake produced a new turn within 2–4 s, both when the thread was cold and when it was already loaded. `selftest-live` ran the full pipeline (simulated hit, wait, server check, queue, wake, confirm) and passed: the app replied `resumed-ok`, and the turn ran in the thread's own working directory.
- **Unit tests:** `python3 -m unittest tests/test_codex_autoresume.py`, 20 tests on Python 3.9 and 3.14. They use fixture lines shaped like real rollouts and cover: parent vs sub-agent, stale snapshots, server says "not yet", re-hits and the cap, already-queued messages, re-wake and give-up, archived threads, partial lines, cancel, restart persistence and dry run.

## Limits

- It relies on Codex internals: the rollout format, `codex queue`, and the `codex://threads/wake/` route. A Codex update could change them. Run `codex-autoresume doctor` after app updates; it checks each dependency.
- Codex's "goal" mode has its own `usageLimited` state. This tool resumes the thread's conversation; it does not toggle the goal itself.
