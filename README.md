# Codex Browser Watchdog

macOS watchdog for cleaning up stale browser automation processes left behind by
Codex Computer Use, Chrome plugin flows, Playwright, Agent Browser, and similar
agent tooling.

This repository is written primarily for agents. The intended user is another
coding agent that needs a small, auditable watchdog it can inspect, test, install,
and operate without guessing.

## Agent Quick Start

```bash
cd /path/to/codex-browser-watchdog
python3 -m unittest discover -s tests -v
python3 src/watchdog.py scan --dry-run --verbose
python3 src/watchdog.py cpu-guard --dry-run --verbose
python3 src/watchdog.py status
```

Only install after the dry run shows normal Chrome, Codex, Codex app-server, and
SkyComputerUseClient on the excluded or observe-only side.

```bash
python3 src/watchdog.py install
plutil -lint "./launchagents/com.johnsig.codex-browser-watchdog.cpu-guard.plist"
plutil -lint "./launchagents/com.johnsig.codex-browser-watchdog.stale-cleanup.plist"
launchctl bootstrap "gui/$(id -u)" "$(pwd)/launchagents/com.johnsig.codex-browser-watchdog.cpu-guard.plist"
launchctl bootstrap "gui/$(id -u)" "$(pwd)/launchagents/com.johnsig.codex-browser-watchdog.stale-cleanup.plist"
```

Uninstall:

```bash
launchctl bootout "gui/$(id -u)" "$(pwd)/launchagents/com.johnsig.codex-browser-watchdog.cpu-guard.plist"
launchctl bootout "gui/$(id -u)" "$(pwd)/launchagents/com.johnsig.codex-browser-watchdog.stale-cleanup.plist"
python3 src/watchdog.py uninstall
```

## What It Does

The watchdog has two launchd jobs:

- `cpu-guard`: runs every 1 hour, samples `top -l 2 -s 1`, keeps only the
  second frame, and requires three consecutive high-CPU samples before cleanup.
- `cleanup-stale`: runs every 6 hours and removes clearly stale orphaned
  automation browser processes and safe temporary profile directories.

It avoids broad process killing. It does not use `killall Chrome`, `pkill -f
Chrome`, or `pkill -f "Chrome Helper"`.

## Safety Model

Process cleanup requires automation evidence:

- `--headless`
- `--remote-debugging-pipe`
- `--remote-debugging-port`
- `ms-playwright`
- `playwright_chromiumdev_profile-`
- `agent-browser-chrome-`
- `mcp-chrome-`
- `browser-use`
- `.openclaw/tmp/agent-browser-chrome-`
- `Google Chrome for Testing`
- `Chromium` with automation profile or remote debugging args

Always excluded:

- normal `/Applications/Google Chrome.app` user profiles without automation args
- AMaster fixed validation Chrome profiles under
  `~/.amaster-browser-profiles/session-a-cdb`,
  `~/.amaster-browser-profiles/session-c-cdc`, and
  `~/.amaster-browser-profiles/session-b-local`
- `/Applications/Codex.app`
- Codex renderer/service/helper processes
- `codex app-server`
- `SkyComputerUseClient`
- `Codex for Chrome`
- `replayd`

Stale process cleanup is killable only when the process is an automation
candidate and `ppid == 1`. Active children of Codex, Codex app-server, or
SkyComputerUseClient are observe-only. When a PID is killable, the watchdog
re-reads PID identity before sending `SIGTERM`, waits 15 seconds, then sends
`SIGKILL` only if PID, start time, and argv still match. Each run is capped at
20 process cleanups and 20 profile cleanups, and a successful emergency cleanup
starts a 30 minute cooldown.

Profile cleanup requires realpath containment in an allowed temp root and an
automation profile name. It refuses normal Chrome profile roots and refuses
profiles referenced by a running process.

## CPU Semantics

macOS reports per-process CPU with one logical CPU as `100%`. A renderer at
`120%` is using about 1.2 logical CPUs.

Emergency cleanup requires three consecutive hourly samples where:

- system CPU used is at least `95%`, and
- candidate total CPU is at least `300%` or candidate max CPU is at least `80%`.

After cleanup the watchdog enters a 30 minute cooldown.

## Files Written on Install

Runtime state, logs, and generated LaunchAgent plist files stay under this
repository checkout so agents can inspect all artifacts in one place:

```text
./state/state.json
./logs/watchdog.log
./launchagents/com.johnsig.codex-browser-watchdog.cpu-guard.plist
./launchagents/com.johnsig.codex-browser-watchdog.stale-cleanup.plist
```

The log rotates at 5 MB and keeps three backups.

## AMaster Fixed Browser Validation

When AMaster A/B/C validation uses fixed Chrome instances, attach with
Playwright over CDP instead of creating new browser state:

```bash
open -na "Google Chrome" --args --user-data-dir=/Users/johnsig/.amaster-browser-profiles/session-a-cdb --remote-debugging-port=9226 --new-window http://120.48.95.161:3100/CDB/issues
open -na "Google Chrome" --args --user-data-dir=/Users/johnsig/.amaster-browser-profiles/session-c-cdc --remote-debugging-port=9229 --new-window http://120.48.95.161:3100/CDC/issues
open -na "Google Chrome" --args --user-data-dir=/Users/johnsig/.amaster-browser-profiles/session-b-local --remote-debugging-port=9231 --new-window http://127.0.0.1:3101/B/issues
npm install
npm run verify:amaster-cdp
npm run verify:amaster-cdp:remote
```

The verification script is read-only. It connects to ports `9226`, `9229`, and
`9231`, lists current pages, and fails when the expected lane URL is not found.
These fixed profiles are excluded from watchdog cleanup even though they use
`--remote-debugging-port`. Use `verify:amaster-cdp:remote` when only A/C remote
evidence is required and the local B server is not running.

## Agent Acceptance Checklist

Before installing or reporting success, run:

```bash
python3 -m unittest discover -s tests -v
python3 src/watchdog.py scan --dry-run --verbose
python3 src/watchdog.py cpu-guard --dry-run --verbose
python3 src/watchdog.py status
```

Verify:

- normal Chrome is not killable
- Codex app processes are not killable
- `codex app-server` is not killable
- `SkyComputerUseClient` is not killable
- stale automation candidates are shown with reasons
- `cpu-guard` writes `state.json`
- no cleanup occurs before three consecutive high CPU samples

## Repository Layout

```text
src/watchdog.py        watchdog implementation and CLI
tests/test_watchdog.py unit tests for classification, state, CPU guard, profiles
docs/agent-usage.md    detailed agent-facing usage contract
logs/.gitkeep          local scratch location, real runtime logs are ignored
```
