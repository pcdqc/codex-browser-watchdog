# Agent Usage Contract

Use this document when an agent wants to evaluate, install, verify, or modify
Codex Browser Watchdog.

## Operating Rules

1. Read `README.md`, `src/watchdog.py`, and `tests/test_watchdog.py`.
2. Run the unit tests before changing behavior.
3. Make process matching stricter when uncertain.
4. Never add broad kill commands.
5. Never treat ordinary Google Chrome user profiles as disposable.
6. Re-run the full acceptance checklist before saying the watchdog is installed
   or working.
7. Keep `cpu-guard` hourly unless the operator explicitly asks for a tighter
   sampling interval.

## Commands

Inspect:

```bash
python3 src/watchdog.py scan --dry-run --verbose
python3 src/watchdog.py status
```

Test:

```bash
python3 -m unittest discover -s tests -v
```

Sample CPU without killing:

```bash
python3 src/watchdog.py cpu-guard --dry-run --verbose
```

Dry-run stale cleanup:

```bash
python3 src/watchdog.py cleanup-stale --dry-run --verbose
```

Install LaunchAgents:

```bash
python3 src/watchdog.py install
plutil -lint "./launchagents/com.johnsig.codex-browser-watchdog.cpu-guard.plist"
plutil -lint "./launchagents/com.johnsig.codex-browser-watchdog.stale-cleanup.plist"
launchctl bootstrap "gui/$(id -u)" "$(pwd)/launchagents/com.johnsig.codex-browser-watchdog.cpu-guard.plist"
launchctl bootstrap "gui/$(id -u)" "$(pwd)/launchagents/com.johnsig.codex-browser-watchdog.stale-cleanup.plist"
```

Verify AMaster fixed Chrome instances:

```bash
npm install
npm run verify:amaster-cdp
npm run verify:amaster-cdp:remote
```

Check launchd:

```bash
launchctl print "gui/$(id -u)/com.johnsig.codex-browser-watchdog.cpu-guard"
launchctl print "gui/$(id -u)/com.johnsig.codex-browser-watchdog.stale-cleanup"
```

Uninstall:

```bash
launchctl bootout "gui/$(id -u)" "$(pwd)/launchagents/com.johnsig.codex-browser-watchdog.cpu-guard.plist"
launchctl bootout "gui/$(id -u)" "$(pwd)/launchagents/com.johnsig.codex-browser-watchdog.stale-cleanup.plist"
python3 src/watchdog.py uninstall
```

## Output Semantics

`scan --dry-run --verbose` emits one line per process:

```text
candidate pid=12345 ppid=1 cpu=126.4 age=03:12:09 reason=ppid_is_1,remote_debugging,playwright_profile action=would_term
observe   pid=22345 ppid=999 cpu=80.0  age=00:20:00 reason=remote_debugging,active_parent_codex action=none
excluded  pid=32345 ppid=1 cpu=0.1   age=22:18:00 reason=normal_user_chrome_profile action=none
```

Meanings:

- `candidate`: automation signature matched. If `ppid == 1`, cleanup may
  terminate it by exact PID after rechecking PID, parent, command, and start
  time.
- `observe`: automation signature matched, but the process still has an active
  parent or is otherwise not safe for immediate cleanup.
- `excluded`: not an automation target, or explicitly protected.

AMaster fixed validation Chrome instances are protected exclusions when their
command line contains one of:

- `.amaster-browser-profiles/session-a-cdb`
- `.amaster-browser-profiles/session-c-cdc`
- `.amaster-browser-profiles/session-b-local`

Agents should attach to these instances with Playwright CDP ports `9226`,
`9229`, and `9231` for read-only page evidence. Do not classify a CDP
attachment/profile mismatch as product failure; report it as browser attachment
mismatch and verify the profile, account, company, and URL lane first. Use
`verify:amaster-cdp:remote` for A/C-only evidence when local B is not running.

Termination fallback:

- Re-read the exact PID immediately before `SIGTERM`.
- Wait 15 seconds after `SIGTERM`.
- Re-read the exact PID again before `SIGKILL`.
- Send `SIGKILL` only when PID, start time, and argv still match.
- Stop after 20 process cleanups and 20 profile cleanups in one run.
- Start a 30 minute cooldown after emergency cleanup.

## State Semantics

State lives at:

```text
./state/state.json
```

Important fields:

- `cpu_samples`: last 12 samples.
- `cooldown_until`: suppresses emergency cleanup until this timestamp.
- `recent_actions`: last 50 cleanup actions, pruned to roughly seven days.

Agents may delete `state.json` only when intentionally resetting watchdog
history. Do not delete it as part of routine verification.

## Modification Guidance

When adding a new browser automation tool:

1. Add a failing unit test that shows the process should be classified as
   `candidate` or `observe_only`.
2. Add the narrowest matching signature to `AUTOMATION_PATTERNS`.
3. If the tool has a controller process, add its parent process to
   `ACTIVE_PARENT_PATTERNS`.
4. If it creates temporary profiles, add a profile-name pattern only when the
   directory is always disposable.
5. Re-run:

```bash
python3 -m unittest discover -s tests -v
python3 src/watchdog.py scan --dry-run --verbose
```

When adding exclusions:

1. Add a failing test that would be killable without the exclusion.
2. Add the narrowest exclusion pattern.
3. Confirm the dry-run line becomes `excluded` or `observe`.

## Non-Goals

- Do not manage normal Chrome windows.
- Do not close active browser automation sessions.
- Do not replace Activity Monitor or a full process supervisor.
- Do not depend on Codex automations to run this watchdog.
