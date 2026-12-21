# codex-autoresume

Automatically continues your Codex desktop app threads when a usage limit resets.

When Codex stops with *"You've hit your usage limit… try again at 5:06 AM"*, this tool waits for the reset and checks that usage is allowed again. Then it sends **"Continue where you left off."** to the same thread. It works with the app closed or the screen locked.

macOS only. One Python file, no dependencies.

## Install

```bash
git clone https://github.com/iamkhalid2/codex-autoresume.git
cd codex-autoresume
python3 codex_autoresume.py install
```

It runs in the background and starts at login. You get a notification when a limit hits and again when the thread continues.

Install options:

- `--message "…"` changes the text sent to the thread
- `--buffer 60` sets how many seconds past the reset it waits
- `--all-sources` also resumes CLI and IDE threads
- `--dry-run` detects hits but never sends anything

## Commands

```bash
codex-autoresume status      # what it's doing and your current limits
codex-autoresume scan        # past limit hits and when they would have resumed
codex-autoresume cancel      # stop a pending resume
codex-autoresume doctor      # check it still works after a Codex update
codex-autoresume uninstall
```

If `codex-autoresume` isn't on your PATH, use `python3 codex_autoresume.py <command>`.

## How it works

1. It reads Codex's session logs (`~/.codex/sessions`) for a turn that ended in a usage-limit error, and takes the exact reset time from the rate-limit data logged there.
2. At the reset, it asks Codex's own server whether usage is allowed again. If not, it waits for the new reset time.
3. It queues the message with `codex queue`, then opens `codex://threads/wake/<id>`. That link is the app's own way of running queued messages.

It skips sub-agent threads (their parent is resumed instead), archived threads, and threads you've already continued. While waiting, it keeps the Mac from idle-sleeping. A closed lid on battery still sleeps the Mac; the resume then runs when it wakes.

## Notes

- It relies on Codex internals that an app update could change. Run `codex-autoresume doctor` after updating.
- Tests: `python3 -m unittest tests/test_codex_autoresume.py`

## License

[MIT](LICENSE)
