#!/usr/bin/env python3
"""Low-risk watchdog for stale browser automation processes on macOS."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

APP_NAME = "CodexBrowserWatchdog"
VERSION = 1
REPO_ROOT = Path(__file__).resolve().parents[1]

CPU_GUARD_LABEL = "com.johnsig.codex-browser-watchdog.cpu-guard"
STALE_CLEANUP_LABEL = "com.johnsig.codex-browser-watchdog.stale-cleanup"

DEFAULT_APP_DIR = REPO_ROOT / "state"
DEFAULT_LOG_DIR = REPO_ROOT / "logs"
DEFAULT_LAUNCH_AGENT_DIR = REPO_ROOT / "launchagents"

STATE_PATH = DEFAULT_APP_DIR / "state.json"
LOG_PATH = DEFAULT_LOG_DIR / "watchdog.log"

CPU_SAMPLE_KEEP = 12
CPU_GUARD_INTERVAL_SECONDS = 3600
STALE_CLEANUP_INTERVAL_SECONDS = 21600
ACTION_KEEP = 50
ACTION_MAX_AGE = dt.timedelta(days=7)
COOLDOWN = dt.timedelta(minutes=30)

SYSTEM_CPU_THRESHOLD = 95.0
CANDIDATE_TOTAL_CPU_THRESHOLD = 300.0
CANDIDATE_MAX_CPU_THRESHOLD = 80.0
CPU_SAMPLE_MAX_GAP = dt.timedelta(
    seconds=int(CPU_GUARD_INTERVAL_SECONDS * 1.25)
)

MAX_PID_CLEANUPS_PER_RUN = 20
MAX_PROFILE_CLEANUPS_PER_RUN = 20

NORMAL_CHROME_PROFILE_ROOT = (
    Path.home() / "Library/Application Support/Google/Chrome"
).resolve()

AUTOMATION_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("headless", "--headless"),
    ("remote_debugging", "--remote-debugging-pipe"),
    ("remote_debugging", "--remote-debugging-port"),
    ("playwright", "ms-playwright"),
    ("playwright_profile", "playwright_chromiumdev_profile-"),
    ("agent_browser_profile", "agent-browser-chrome-"),
    ("mcp_chrome_profile", "mcp-chrome-"),
    ("browser_use", "browser-use"),
    ("openclaw_agent_browser", ".openclaw/tmp/agent-browser-chrome-"),
    ("chrome_for_testing", "Google Chrome for Testing"),
)

EXCLUDE_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("codex_main_process", "/Applications/Codex.app"),
    ("codex_renderer_or_service", "Codex (Renderer)"),
    ("codex_renderer_or_service", "Codex (Service)"),
    ("codex_helper", "Codex Helper"),
    ("codex_app_server", "codex app-server"),
    ("sky_computer_use_client", "SkyComputerUseClient"),
    ("codex_for_chrome_extension_host", "Codex for Chrome"),
    ("replayd", "replayd"),
)

ACTIVE_PARENT_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("active_parent_codex", "/Applications/Codex.app"),
    ("active_parent_codex", "Codex Helper"),
    ("active_parent_codex", "Codex (Renderer)"),
    ("active_parent_codex", "Codex (Service)"),
    ("active_parent_codex", "codex app-server"),
    ("active_parent_sky_computer_use_client", "SkyComputerUseClient"),
)

PROFILE_NAME_PATTERNS = (
    "playwright_chromiumdev_profile-",
    "agent-browser-chrome-",
    "mcp-chrome-",
)

AMASTER_FIXED_VALIDATION_PROFILE_PATTERNS = (
    ".amaster-browser-profiles/session-a-cdb",
    ".amaster-browser-profiles/session-c-cdc",
    ".amaster-browser-profiles/session-b-local",
)


@dataclass
class ProcessInfo:
    pid: int
    ppid: int
    pcpu: float
    start_time: dt.datetime
    command: str

    @property
    def age(self) -> dt.timedelta:
        return now_utc() - self.start_time


@dataclass
class Classification:
    kind: str
    reasons: List[str]


@dataclass
class CpuSample:
    ts: dt.datetime
    system_used_pct: float
    candidate_total_pcpu: float
    candidate_max_pcpu: float
    candidate_pids: List[int]

    def to_json(self) -> Dict[str, Any]:
        return {
            "ts": self.ts.isoformat(),
            "system_used_pct": self.system_used_pct,
            "candidate_total_pcpu": self.candidate_total_pcpu,
            "candidate_max_pcpu": self.candidate_max_pcpu,
            "candidate_pids": self.candidate_pids,
        }

    @classmethod
    def from_json(cls, payload: Dict[str, Any]) -> "CpuSample":
        return cls(
            ts=parse_iso_datetime(str(payload["ts"])),
            system_used_pct=float(payload["system_used_pct"]),
            candidate_total_pcpu=float(payload["candidate_total_pcpu"]),
            candidate_max_pcpu=float(payload["candidate_max_pcpu"]),
            candidate_pids=[int(pid) for pid in payload.get("candidate_pids", [])],
        )


@dataclass
class State:
    cpu_samples: List[CpuSample] = field(default_factory=list)
    last_cleanup_ts: Optional[dt.datetime] = None
    cooldown_until: Optional[dt.datetime] = None
    recent_actions: List[Dict[str, Any]] = field(default_factory=list)

    def add_cpu_sample(self, sample: CpuSample) -> None:
        self.cpu_samples.append(sample)
        self.cpu_samples = self.cpu_samples[-CPU_SAMPLE_KEEP:]

    def add_action(self, action: Dict[str, Any]) -> None:
        self.recent_actions.append(action)
        cutoff = now_utc() - ACTION_MAX_AGE
        kept = []
        for item in self.recent_actions:
            item_ts = try_parse_iso_datetime(str(item.get("ts", "")))
            if item_ts is None or item_ts >= cutoff:
                kept.append(item)
        self.recent_actions = kept[-ACTION_KEEP:]

    def to_json(self) -> Dict[str, Any]:
        return {
            "version": VERSION,
            "cpu_samples": [sample.to_json() for sample in self.cpu_samples],
            "last_cleanup_ts": self.last_cleanup_ts.isoformat()
            if self.last_cleanup_ts
            else None,
            "cooldown_until": self.cooldown_until.isoformat()
            if self.cooldown_until
            else None,
            "recent_actions": self.recent_actions,
        }

    @classmethod
    def from_json(cls, payload: Dict[str, Any]) -> "State":
        state = cls(
            cpu_samples=[
                CpuSample.from_json(sample)
                for sample in payload.get("cpu_samples", [])[-CPU_SAMPLE_KEEP:]
            ],
            last_cleanup_ts=try_parse_iso_datetime(payload.get("last_cleanup_ts")),
            cooldown_until=try_parse_iso_datetime(payload.get("cooldown_until")),
            recent_actions=list(payload.get("recent_actions", []))[-ACTION_KEEP:],
        )
        return state


@dataclass
class ProfileDecision:
    allowed: bool
    reasons: List[str]


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_iso_datetime(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def try_parse_iso_datetime(value: Any) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        return parse_iso_datetime(str(value))
    except ValueError:
        return None


def ensure_dirs() -> None:
    DEFAULT_APP_DIR.mkdir(parents=True, exist_ok=True)
    DEFAULT_LOG_DIR.mkdir(parents=True, exist_ok=True)


def log(message: str) -> None:
    ensure_dirs()
    rotate_log_if_needed(LOG_PATH)
    ts = now_utc().astimezone().isoformat(timespec="seconds")
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(f"{ts} {message}\n")


def rotate_log_if_needed(path: Path, max_bytes: int = 5 * 1024 * 1024, backups: int = 3) -> None:
    if not path.exists() or path.stat().st_size < max_bytes:
        return
    for idx in range(backups, 0, -1):
        source = path.with_name(f"{path.name}.{idx}")
        target = path.with_name(f"{path.name}.{idx + 1}")
        if idx == backups and source.exists():
            source.unlink()
        elif source.exists():
            source.rename(target)
    path.rename(path.with_name(f"{path.name}.1"))


def load_state(path: Path = STATE_PATH) -> State:
    if not path.exists():
        return State()
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return State.from_json(payload)
    except (json.JSONDecodeError, OSError, KeyError, TypeError, ValueError) as exc:
        log(f"state_load_error path={path} error={exc}")
        return State()


def save_state(path: Path, state: State) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(state.to_json(), handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def run_command(args: Sequence[str]) -> str:
    completed = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    return completed.stdout.decode("utf-8", errors="replace")


def list_processes(top_cpu: Optional[Dict[int, float]] = None) -> List[ProcessInfo]:
    output = run_command(["ps", "-ww", "-axo", "pid=,ppid=,pcpu=,lstart=,command="])
    processes = []
    for line in output.splitlines():
        parsed = parse_ps_line(line)
        if parsed is None:
            continue
        if top_cpu and parsed.pid in top_cpu:
            parsed.pcpu = top_cpu[parsed.pid]
        processes.append(parsed)
    return processes


def parse_ps_line(line: str) -> Optional[ProcessInfo]:
    match = re.match(
        r"^\s*(?P<pid>\d+)\s+(?P<ppid>\d+)\s+(?P<pcpu>[\d.]+)\s+"
        r"(?P<lstart>\w{3}\s+\w{3}\s+\d+\s+\d\d:\d\d:\d\d\s+\d{4})\s+(?P<command>.*)$",
        line,
    )
    if not match:
        return None
    try:
        start = dt.datetime.strptime(match.group("lstart"), "%a %b %d %H:%M:%S %Y")
        local_start = start.astimezone() if start.tzinfo else start.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
        return ProcessInfo(
            pid=int(match.group("pid")),
            ppid=int(match.group("ppid")),
            pcpu=float(match.group("pcpu")),
            start_time=local_start.astimezone(dt.timezone.utc),
            command=match.group("command"),
        )
    except ValueError:
        return None


def classify_process(
    proc: ProcessInfo, process_by_pid: Optional[Dict[int, ProcessInfo]] = None
) -> Classification:
    command = proc.command
    exclusion_reasons = match_exclusion_reasons(command)
    if is_normal_user_chrome(command):
        exclusion_reasons.append("normal_user_chrome_profile")
    if is_amaster_fixed_validation_chrome(command):
        exclusion_reasons.append("amaster_fixed_validation_profile")
    if exclusion_reasons:
        return Classification("excluded", unique(exclusion_reasons))

    candidate_reasons = match_automation_reasons(command)
    if "Chromium" in command and candidate_reasons:
        candidate_reasons.append("chromium_automation")
    if not candidate_reasons:
        return Classification("excluded", ["no_automation_signature"])

    if proc.ppid == 1:
        candidate_reasons.append("ppid_is_1")
        return Classification("candidate", unique(candidate_reasons))

    parent = process_by_pid.get(proc.ppid) if process_by_pid else None
    if parent:
        active_parent_reasons = match_active_parent_reasons(parent.command)
        if active_parent_reasons:
            return Classification(
                "observe_only",
                unique(candidate_reasons + active_parent_reasons),
            )

    return Classification("observe_only", unique(candidate_reasons + ["has_parent"]))


def match_automation_reasons(command: str) -> List[str]:
    reasons = [
        reason for reason, pattern in AUTOMATION_PATTERNS if pattern in command
    ]
    if "Chromium" in command and (
        "--remote-debugging-" in command
        or any(profile in command for profile in PROFILE_NAME_PATTERNS)
    ):
        reasons.append("chromium_automation")
    return unique(reasons)


def match_exclusion_reasons(command: str) -> List[str]:
    reasons = [reason for reason, pattern in EXCLUDE_PATTERNS if pattern in command]
    if command.strip() == "replayd":
        reasons.append("replayd")
    return unique(reasons)


def match_active_parent_reasons(command: str) -> List[str]:
    return unique([reason for reason, pattern in ACTIVE_PARENT_PATTERNS if pattern in command])


def is_normal_user_chrome(command: str) -> bool:
    return (
        "/Applications/Google Chrome.app" in command
        and not match_automation_reasons(command)
        and "Google Chrome for Testing" not in command
    )


def is_amaster_fixed_validation_chrome(command: str) -> bool:
    return (
        "/Applications/Google Chrome.app" in command
        and "--remote-debugging-port=" in command
        and any(pattern in command for pattern in AMASTER_FIXED_VALIDATION_PROFILE_PATTERNS)
    )


def unique(items: Iterable[str]) -> List[str]:
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def is_killable_stale_candidate(proc: ProcessInfo, classification: Classification) -> bool:
    return proc.ppid == 1 and classification.kind == "candidate"


def is_killable_cpu_candidate(
    proc: ProcessInfo,
    classification: Classification,
    high_cpu_pid_history: Optional[Sequence[int]] = None,
) -> bool:
    if is_killable_stale_candidate(proc, classification):
        return True
    if classification.kind != "observe_only":
        return False
    if proc.age < dt.timedelta(hours=1):
        return False
    if high_cpu_pid_history and proc.pid not in high_cpu_pid_history:
        return False
    strong_profile = any(pattern in proc.command for pattern in PROFILE_NAME_PATTERNS)
    return strong_profile and "has_parent" in classification.reasons


def parse_top_snapshot(output: str) -> Tuple[float, Dict[int, float]]:
    frames = output.split("Processes:")
    if len(frames) < 3:
        raise ValueError("top output does not contain two samples")
    second = "Processes:" + frames[-1]
    idle = parse_idle_pct(second)
    cpu_by_pid = parse_top_pid_cpu(second)
    return 100.0 - idle, cpu_by_pid


def parse_idle_pct(frame: str) -> float:
    match = re.search(r"CPU usage:.*?([\d.]+)% idle", frame)
    if not match:
        raise ValueError("could not parse idle CPU from top output")
    return float(match.group(1))


def parse_top_pid_cpu(frame: str) -> Dict[int, float]:
    cpu_by_pid: Dict[int, float] = {}
    for line in frame.splitlines():
        match = re.match(r"^\s*(?P<pid>\d+)\s+(?P<cpu>[\d.]+)%\s+", line)
        if match:
            cpu_by_pid[int(match.group("pid"))] = float(match.group("cpu"))
    return cpu_by_pid


def sample_cpu_and_processes() -> Tuple[CpuSample, List[ProcessInfo]]:
    top_output = run_command(["top", "-l", "2", "-s", "1", "-stats", "pid,cpu,command"])
    system_used_pct, top_cpu = parse_top_snapshot(top_output)
    processes = list_processes(top_cpu)
    process_by_pid = {proc.pid: proc for proc in processes}
    candidate_pids: List[int] = []
    candidate_total = 0.0
    candidate_max = 0.0
    for proc in processes:
        classification = classify_process(proc, process_by_pid)
        if classification.kind in ("candidate", "observe_only"):
            candidate_pids.append(proc.pid)
            candidate_total += proc.pcpu
            candidate_max = max(candidate_max, proc.pcpu)
    sample = CpuSample(
        ts=now_utc(),
        system_used_pct=system_used_pct,
        candidate_total_pcpu=candidate_total,
        candidate_max_pcpu=candidate_max,
        candidate_pids=candidate_pids,
    )
    return sample, processes


def should_enter_emergency(
    samples: Sequence[CpuSample],
    *,
    now: Optional[dt.datetime] = None,
    cooldown_until: Optional[dt.datetime] = None,
) -> bool:
    current_time = now or now_utc()
    if cooldown_until and cooldown_until > current_time:
        return False
    if len(samples) < 3:
        return False
    recent = list(samples)[-3:]
    if current_time - recent[-1].ts > CPU_SAMPLE_MAX_GAP:
        return False
    gaps = [recent[idx + 1].ts - recent[idx].ts for idx in range(2)]
    if any(gap <= dt.timedelta(0) or gap > CPU_SAMPLE_MAX_GAP for gap in gaps):
        return False
    return all(is_high_cpu_sample(sample) for sample in recent)


def is_high_cpu_sample(sample: CpuSample) -> bool:
    return sample.system_used_pct >= SYSTEM_CPU_THRESHOLD and (
        sample.candidate_total_pcpu >= CANDIDATE_TOTAL_CPU_THRESHOLD
        or sample.candidate_max_pcpu >= CANDIDATE_MAX_CPU_THRESHOLD
    )


def extract_profile_dirs(command: str) -> List[Path]:
    dirs: List[Path] = []
    for match in re.finditer(r"--user-data-dir=(?:\"([^\"]+)\"|'([^']+)'|(\S+))", command):
        raw = next(group for group in match.groups() if group)
        dirs.append(Path(raw))
    return dirs


def discover_stale_profile_dirs(
    running_processes: Sequence[ProcessInfo],
    *,
    env: Optional[Dict[str, str]] = None,
    roots: Optional[Sequence[Path]] = None,
) -> List[Path]:
    env = env or os.environ
    search_roots = list(roots) if roots is not None else allowed_temp_roots(env)
    discovered: List[Path] = []
    for root in search_roots:
        if not root.exists() or not root.is_dir():
            continue
        for profile_dir in iter_profile_dirs(root):
            decision = profile_cleanup_decision(profile_dir, running_processes, env=env)
            if decision.allowed:
                discovered.append(profile_dir)
    return sorted(unique_paths(discovered), key=str)


def iter_profile_dirs(root: Path) -> Iterable[Path]:
    try:
        for child in root.iterdir():
            if child.is_dir() and any(
                pattern in child.name for pattern in PROFILE_NAME_PATTERNS
            ):
                yield child
    except OSError:
        return


def profile_cleanup_decision(
    profile_dir: Path,
    running_processes: Sequence[ProcessInfo],
    *,
    env: Optional[Dict[str, str]] = None,
) -> ProfileDecision:
    env = env or os.environ
    reasons: List[str] = []
    try:
        resolved = profile_dir.expanduser().resolve()
    except OSError:
        return ProfileDecision(False, ["realpath_failed"])

    if is_path_inside(resolved, NORMAL_CHROME_PROFILE_ROOT):
        return ProfileDecision(False, ["normal_chrome_profile_root"])

    for proc in running_processes:
        if str(profile_dir) in proc.command or str(resolved) in proc.command:
            return ProfileDecision(False, ["profile_in_use"])

    allowed_roots = allowed_temp_roots(env)
    if not any(is_path_inside(resolved, root) for root in allowed_roots):
        return ProfileDecision(False, ["outside_allowed_temp_roots"])

    if not any(pattern in resolved.name for pattern in PROFILE_NAME_PATTERNS):
        return ProfileDecision(False, ["profile_name_not_automation"])

    reasons.append("allowed_temp_root")
    reasons.append("automation_profile_name")
    return ProfileDecision(True, reasons)


def allowed_temp_roots(env: Dict[str, str]) -> List[Path]:
    roots = []
    tmpdir = env.get("TMPDIR")
    if tmpdir:
        roots.append(Path(tmpdir).expanduser().resolve())
    roots.extend(
        [
            Path("/tmp").resolve(),
            Path("/private/tmp").resolve(),
            Path("/var/folders").resolve(),
            (Path.home() / ".openclaw/tmp").resolve(),
            (Path.home() / ".cache/ms-playwright").resolve(),
            (Path.home() / "Library/Caches/ms-playwright").resolve(),
        ]
    )
    return unique_paths(roots)


def unique_paths(paths: Iterable[Path]) -> List[Path]:
    seen = set()
    result: List[Path] = []
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def is_path_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def format_age(age: dt.timedelta) -> str:
    total = max(0, int(age.total_seconds()))
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_scan_lines(
    processes: Sequence[ProcessInfo],
    *,
    dry_run: bool,
    verbose: bool,
    now: Optional[dt.datetime] = None,
) -> List[str]:
    current_time = now or now_utc()
    process_by_pid = {proc.pid: proc for proc in processes}
    lines = []
    for proc in sorted(processes, key=lambda item: (-item.pcpu, item.pid)):
        classification = classify_process(proc, process_by_pid)
        if not verbose and classification.kind == "excluded":
            continue
        killable = is_killable_stale_candidate(proc, classification)
        action = "would_term" if dry_run and killable else "term" if killable else "none"
        label = classification.kind
        if label == "candidate":
            label = "candidate"
        elif label == "observe_only":
            label = "observe"
        else:
            label = "excluded "
        age = current_time - proc.start_time
        lines.append(
            f"{label:<9} pid={proc.pid:<6} ppid={proc.ppid:<6} "
            f"cpu={proc.pcpu:<6.1f} age={format_age(age)} "
            f"reason={','.join(classification.reasons)} action={action}"
        )
    return lines


def terminate_process(proc: ProcessInfo, state: State, *, dry_run: bool = False) -> bool:
    before = read_process(proc.pid)
    if before is None:
        return False
    classification = classify_process(before, {before.pid: before})
    if not is_killable_stale_candidate(before, classification):
        log(f"skip_pid pid={proc.pid} reason=recheck_not_killable")
        return False
    if dry_run:
        log(f"dry_run_would_term pid={proc.pid} reason={','.join(classification.reasons)}")
        return False

    os.kill(proc.pid, signal.SIGTERM)
    log(f"term_sent pid={proc.pid} reason={','.join(classification.reasons)}")
    time.sleep(15)
    after = read_process(proc.pid)
    if after is None:
        state.add_action({"ts": now_utc().isoformat(), "pid": proc.pid, "action": "term"})
        return True
    if after.start_time == before.start_time and after.command == before.command:
        os.kill(proc.pid, signal.SIGKILL)
        log(f"kill_sent pid={proc.pid} reason=still_alive_after_term")
        state.add_action({"ts": now_utc().isoformat(), "pid": proc.pid, "action": "kill"})
        return True
    log(f"skip_kill pid={proc.pid} reason=pid_reuse_or_command_changed")
    return False


def read_process(pid: int) -> Optional[ProcessInfo]:
    try:
        output = run_command(["ps", "-ww", "-p", str(pid), "-o", "pid=,ppid=,pcpu=,lstart=,command="])
    except subprocess.CalledProcessError:
        return None
    for line in output.splitlines():
        parsed = parse_ps_line(line)
        if parsed:
            return parsed
    return None


def cleanup_stale(*, dry_run: bool = False, verbose: bool = False) -> int:
    state = load_state()
    processes = list_processes()
    process_by_pid = {proc.pid: proc for proc in processes}
    cleaned = 0
    for proc in processes:
        if cleaned >= MAX_PID_CLEANUPS_PER_RUN:
            break
        classification = classify_process(proc, process_by_pid)
        if is_killable_stale_candidate(proc, classification):
            if verbose:
                print(
                    f"cleanup pid={proc.pid} reason={','.join(classification.reasons)} dry_run={dry_run}"
                )
            if terminate_process(proc, state, dry_run=dry_run):
                cleaned += 1

    profile_cleaned = cleanup_stale_profiles(processes, state, dry_run=dry_run, verbose=verbose)
    if cleaned or profile_cleaned:
        state.last_cleanup_ts = now_utc()
        state.cooldown_until = now_utc() + COOLDOWN
    save_state(STATE_PATH, state)
    return cleaned + profile_cleaned


def cleanup_stale_profiles(
    processes: Sequence[ProcessInfo],
    state: State,
    *,
    dry_run: bool = False,
    verbose: bool = False,
) -> int:
    removed = 0
    profile_dirs = discover_stale_profile_dirs(processes)
    for profile_dir in profile_dirs:
        if removed >= MAX_PROFILE_CLEANUPS_PER_RUN:
            return removed
        if not profile_dir.exists():
            continue
        age = now_utc() - dt.datetime.fromtimestamp(
            profile_dir.stat().st_mtime, tz=dt.timezone.utc
        )
        if age < dt.timedelta(hours=6):
            continue
        decision = profile_cleanup_decision(profile_dir, processes)
        if verbose:
            print(
                f"profile path={profile_dir} allowed={decision.allowed} reason={','.join(decision.reasons)}"
            )
        if not decision.allowed:
            continue
        if dry_run:
            log(f"dry_run_would_remove_profile path={profile_dir}")
            continue
        shutil.rmtree(profile_dir)
        state.add_action(
            {"ts": now_utc().isoformat(), "profile": str(profile_dir), "action": "rmtree"}
        )
        log(f"profile_removed path={profile_dir}")
        removed += 1
    return removed


def run_cpu_guard(*, dry_run: bool = False, verbose: bool = False) -> int:
    state = load_state()
    sample, processes = sample_cpu_and_processes()
    state.add_cpu_sample(sample)
    save_state(STATE_PATH, state)
    if verbose:
        print(json.dumps(sample.to_json(), indent=2))
    if not should_enter_emergency(
        state.cpu_samples,
        now=sample.ts,
        cooldown_until=state.cooldown_until,
    ):
        log(
            "cpu_guard_observe "
            f"system={sample.system_used_pct:.1f} "
            f"candidate_total={sample.candidate_total_pcpu:.1f} "
            f"candidate_max={sample.candidate_max_pcpu:.1f}"
        )
        return 0

    log(
        "cpu_guard_emergency "
        f"system={sample.system_used_pct:.1f} "
        f"candidate_total={sample.candidate_total_pcpu:.1f} "
        f"candidate_max={sample.candidate_max_pcpu:.1f}"
    )
    process_by_pid = {proc.pid: proc for proc in processes}
    cleaned = 0
    high_history = [pid for recent in state.cpu_samples[-3:] for pid in recent.candidate_pids]
    for proc in processes:
        if cleaned >= MAX_PID_CLEANUPS_PER_RUN:
            break
        classification = classify_process(proc, process_by_pid)
        if is_killable_cpu_candidate(proc, classification, high_history):
            if terminate_process(proc, state, dry_run=dry_run):
                cleaned += 1
    if cleaned:
        state.last_cleanup_ts = now_utc()
        state.cooldown_until = now_utc() + COOLDOWN
        save_state(STATE_PATH, state)
    return cleaned


def install() -> None:
    ensure_dirs()
    python = resolve_python()
    script = Path(__file__).resolve()
    DEFAULT_LAUNCH_AGENT_DIR.mkdir(parents=True, exist_ok=True)
    write_launch_agent(
        DEFAULT_LAUNCH_AGENT_DIR / f"{CPU_GUARD_LABEL}.plist",
        CPU_GUARD_LABEL,
        [python, str(script), "cpu-guard"],
        CPU_GUARD_INTERVAL_SECONDS,
    )
    write_launch_agent(
        DEFAULT_LAUNCH_AGENT_DIR / f"{STALE_CLEANUP_LABEL}.plist",
        STALE_CLEANUP_LABEL,
        [python, str(script), "cleanup-stale"],
        STALE_CLEANUP_INTERVAL_SECONDS,
    )
    print(f"installed {CPU_GUARD_LABEL}")
    print(f"installed {STALE_CLEANUP_LABEL}")
    print("load with:")
    print(
        f'launchctl bootstrap "gui/$(id -u)" "{DEFAULT_LAUNCH_AGENT_DIR / f"{CPU_GUARD_LABEL}.plist"}"'
    )
    print(
        f'launchctl bootstrap "gui/$(id -u)" "{DEFAULT_LAUNCH_AGENT_DIR / f"{STALE_CLEANUP_LABEL}.plist"}"'
    )


def uninstall() -> None:
    for label in (CPU_GUARD_LABEL, STALE_CLEANUP_LABEL):
        path = DEFAULT_LAUNCH_AGENT_DIR / f"{label}.plist"
        if path.exists():
            path.unlink()
            print(f"removed {path}")


def resolve_python() -> str:
    for candidate in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"):
        if Path(candidate).exists():
            return candidate
    found = shutil.which("python3")
    if found:
        return found
    raise RuntimeError("python3 not found")


def write_launch_agent(path: Path, label: str, args: Sequence[str], interval: int) -> None:
    payload = {
        "Label": label,
        "ProgramArguments": list(args),
        "StartInterval": interval,
        "RunAtLoad": False,
        "StandardOutPath": str(LOG_PATH),
        "StandardErrorPath": str(LOG_PATH),
    }
    with path.open("wb") as handle:
        plistlib.dump(payload, handle, sort_keys=True)


def print_status() -> None:
    state = load_state()
    payload = state.to_json()
    payload["paths"] = {
        "state": str(STATE_PATH),
        "log": str(LOG_PATH),
        "launch_agents": str(DEFAULT_LAUNCH_AGENT_DIR),
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def scan(*, dry_run: bool, verbose: bool) -> int:
    processes = list_processes()
    lines = format_scan_lines(processes, dry_run=dry_run, verbose=verbose)
    for line in lines:
        print(line)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan_parser = subparsers.add_parser("scan", help="scan browser automation processes")
    scan_parser.add_argument("--dry-run", action="store_true")
    scan_parser.add_argument("--verbose", action="store_true")

    cpu_parser = subparsers.add_parser("cpu-guard", help="sample CPU and clean confirmed emergencies")
    cpu_parser.add_argument("--dry-run", action="store_true")
    cpu_parser.add_argument("--verbose", action="store_true")

    cleanup_parser = subparsers.add_parser("cleanup-stale", help="clean stale automation leftovers")
    cleanup_parser.add_argument("--dry-run", action="store_true")
    cleanup_parser.add_argument("--verbose", action="store_true")

    subparsers.add_parser("install", help="write LaunchAgent plist files")
    subparsers.add_parser("uninstall", help="remove LaunchAgent plist files")
    subparsers.add_parser("status", help="print watchdog state")

    args = parser.parse_args(argv)
    if args.command == "scan":
        return scan(dry_run=args.dry_run, verbose=args.verbose)
    if args.command == "cpu-guard":
        return run_cpu_guard(dry_run=args.dry_run, verbose=args.verbose)
    if args.command == "cleanup-stale":
        return cleanup_stale(dry_run=args.dry_run, verbose=args.verbose)
    if args.command == "install":
        install()
        return 0
    if args.command == "uninstall":
        uninstall()
        return 0
    if args.command == "status":
        print_status()
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
