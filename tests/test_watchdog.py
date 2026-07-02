import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import watchdog


class WatchdogProcessTests(unittest.TestCase):
    def test_classifies_playwright_orphan_as_killable_candidate(self):
        proc = watchdog.ProcessInfo(
            pid=101,
            ppid=1,
            pcpu=126.4,
            start_time=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3),
            command="/tmp/ms-playwright/chromium --remote-debugging-port=9222 --user-data-dir=/tmp/playwright_chromiumdev_profile-a",
        )

        classification = watchdog.classify_process(proc)

        self.assertEqual(classification.kind, "candidate")
        self.assertIn("ppid_is_1", classification.reasons)
        self.assertIn("remote_debugging", classification.reasons)
        self.assertIn("playwright", classification.reasons)
        self.assertTrue(watchdog.is_killable_stale_candidate(proc, classification))

    def test_excludes_normal_user_chrome_without_automation_flags(self):
        proc = watchdog.ProcessInfo(
            pid=102,
            ppid=1,
            pcpu=0.2,
            start_time=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12),
            command="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default",
        )

        classification = watchdog.classify_process(proc)

        self.assertEqual(classification.kind, "excluded")
        self.assertIn("normal_user_chrome_profile", classification.reasons)
        self.assertFalse(watchdog.is_killable_stale_candidate(proc, classification))

    def test_excludes_codex_and_skycomputeruse_processes(self):
        commands = [
            "/Applications/Codex.app/Contents/MacOS/Codex",
            "Codex Helper (Renderer)",
            "codex app-server --port 1234",
            "SkyComputerUseClient --session abc",
        ]

        for idx, command in enumerate(commands):
            with self.subTest(command=command):
                proc = watchdog.ProcessInfo(
                    pid=200 + idx,
                    ppid=1,
                    pcpu=10,
                    start_time=dt.datetime.now(dt.timezone.utc),
                    command=command,
                )
                classification = watchdog.classify_process(proc)
                self.assertEqual(classification.kind, "excluded")
                self.assertFalse(watchdog.is_killable_stale_candidate(proc, classification))

    def test_observes_candidate_with_active_codex_parent(self):
        proc = watchdog.ProcessInfo(
            pid=301,
            ppid=300,
            pcpu=90,
            start_time=dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20),
            command="/tmp/agent-browser-chrome-x/Chromium --remote-debugging-pipe --user-data-dir=/tmp/agent-browser-chrome-x",
        )
        parent = watchdog.ProcessInfo(
            pid=300,
            ppid=1,
            pcpu=1,
            start_time=dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=30),
            command="codex app-server",
        )

        classification = watchdog.classify_process(proc, {300: parent})

        self.assertEqual(classification.kind, "observe_only")
        self.assertIn("active_parent_codex", classification.reasons)
        self.assertFalse(watchdog.is_killable_stale_candidate(proc, classification))

    def test_excludes_amaster_fixed_validation_chrome_profiles(self):
        commands = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/Users/johnsig/.amaster-browser-profiles/session-a-cdb --remote-debugging-port=9226 --new-window http://120.48.95.161:3100/CDB/issues",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/Users/johnsig/.amaster-browser-profiles/session-c-cdc --remote-debugging-port=9229 --new-window http://120.48.95.161:3100/CDC/issues",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/Users/johnsig/.amaster-browser-profiles/session-b-local --remote-debugging-port=9231 --new-window http://127.0.0.1:3101/B/issues",
        ]

        for idx, command in enumerate(commands):
            with self.subTest(command=command):
                proc = watchdog.ProcessInfo(
                    pid=400 + idx,
                    ppid=1,
                    pcpu=30,
                    start_time=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6),
                    command=command,
                )
                classification = watchdog.classify_process(proc)
                self.assertEqual(classification.kind, "excluded")
                self.assertIn("amaster_fixed_validation_profile", classification.reasons)
                self.assertFalse(watchdog.is_killable_stale_candidate(proc, classification))


class StateAndCpuGuardTests(unittest.TestCase):
    def test_three_hourly_high_cpu_samples_trigger_emergency(self):
        now = dt.datetime(2026, 7, 1, 12, 0, tzinfo=dt.timezone.utc)
        samples = [
            watchdog.CpuSample(
                ts=now - dt.timedelta(hours=2),
                system_used_pct=96,
                candidate_total_pcpu=301,
                candidate_max_pcpu=70,
                candidate_pids=[1],
            ),
            watchdog.CpuSample(
                ts=now - dt.timedelta(hours=1),
                system_used_pct=98,
                candidate_total_pcpu=100,
                candidate_max_pcpu=82,
                candidate_pids=[2],
            ),
            watchdog.CpuSample(
                ts=now,
                system_used_pct=97,
                candidate_total_pcpu=310,
                candidate_max_pcpu=90,
                candidate_pids=[3],
            ),
        ]

        self.assertTrue(watchdog.should_enter_emergency(samples, now=now))

    def test_hourly_cpu_samples_expire_when_newest_sample_is_too_old(self):
        now = dt.datetime(2026, 7, 1, 15, 0, tzinfo=dt.timezone.utc)
        samples = [
            watchdog.CpuSample(now - dt.timedelta(hours=4), 96, 301, 70, [1]),
            watchdog.CpuSample(now - dt.timedelta(hours=3), 98, 100, 82, [2]),
            watchdog.CpuSample(now - dt.timedelta(hours=2), 97, 310, 90, [3]),
        ]

        self.assertFalse(watchdog.should_enter_emergency(samples, now=now))

    def test_two_high_cpu_samples_do_not_trigger_emergency(self):
        now = dt.datetime(2026, 7, 1, 12, 20, tzinfo=dt.timezone.utc)
        samples = [
            watchdog.CpuSample(now - dt.timedelta(minutes=10), 96, 301, 70, [1]),
            watchdog.CpuSample(now, 98, 100, 82, [2]),
        ]

        self.assertFalse(watchdog.should_enter_emergency(samples, now=now))

    def test_cooldown_suppresses_emergency(self):
        now = dt.datetime(2026, 7, 1, 12, 30, tzinfo=dt.timezone.utc)
        samples = [
            watchdog.CpuSample(now - dt.timedelta(minutes=20), 96, 301, 70, [1]),
            watchdog.CpuSample(now - dt.timedelta(minutes=10), 98, 100, 82, [2]),
            watchdog.CpuSample(now, 97, 310, 90, [3]),
        ]

        self.assertFalse(
            watchdog.should_enter_emergency(
                samples,
                now=now,
                cooldown_until=now + dt.timedelta(minutes=5),
            )
        )

    def test_state_round_trip_keeps_recent_samples_and_actions(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            state = watchdog.State()
            base = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
            for idx in range(15):
                state.add_cpu_sample(
                    watchdog.CpuSample(
                        ts=base + dt.timedelta(minutes=idx),
                        system_used_pct=90,
                        candidate_total_pcpu=idx,
                        candidate_max_pcpu=idx,
                        candidate_pids=[idx],
                    )
                )
            for idx in range(60):
                state.add_action({"ts": (base + dt.timedelta(minutes=idx)).isoformat(), "pid": idx})

            watchdog.save_state(path, state)
            loaded = watchdog.load_state(path)

            self.assertEqual(len(loaded.cpu_samples), 12)
            self.assertEqual(loaded.cpu_samples[0].candidate_pids, [3])
            self.assertEqual(len(loaded.recent_actions), 50)
            self.assertEqual(loaded.recent_actions[0]["pid"], 10)
            self.assertTrue(path.exists())


class ProfileCleanupTests(unittest.TestCase):
    def test_profile_dir_inside_allowed_tmp_root_is_deletable_when_unreferenced(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            profile = root / "playwright_chromiumdev_profile-a"
            profile.mkdir()
            env = {"TMPDIR": str(root)}
            decision = watchdog.profile_cleanup_decision(profile, [], env=env)

            self.assertTrue(decision.allowed)
            self.assertIn("allowed_temp_root", decision.reasons)

    def test_profile_dir_under_normal_chrome_profile_is_rejected(self):
        home = Path.home()
        profile = home / "Library/Application Support/Google/Chrome/Default"

        decision = watchdog.profile_cleanup_decision(profile, [], env={"TMPDIR": "/tmp"})

        self.assertFalse(decision.allowed)
        self.assertIn("normal_chrome_profile_root", decision.reasons)

    def test_profile_dir_referenced_by_running_process_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            profile = root / "agent-browser-chrome-a"
            profile.mkdir()
            proc = watchdog.ProcessInfo(
                pid=500,
                ppid=1,
                pcpu=0,
                start_time=dt.datetime.now(dt.timezone.utc),
                command=f"Chromium --user-data-dir={profile}",
            )

            decision = watchdog.profile_cleanup_decision(profile, [proc], env={"TMPDIR": str(root)})

            self.assertFalse(decision.allowed)
            self.assertIn("profile_in_use", decision.reasons)

    def test_extracts_user_data_dirs_from_commands(self):
        command = "Chromium --remote-debugging-port=0 --user-data-dir=/tmp/agent-browser-chrome-a"

        self.assertEqual(
            watchdog.extract_profile_dirs(command),
            [Path("/tmp/agent-browser-chrome-a")],
        )

    def test_discovers_stale_unreferenced_profile_directories_from_tmp_roots(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            stale_profile = root / "agent-browser-chrome-stale"
            active_profile = root / "agent-browser-chrome-active"
            unrelated = root / "not-a-browser-profile"
            stale_profile.mkdir()
            active_profile.mkdir()
            unrelated.mkdir()
            proc = watchdog.ProcessInfo(
                pid=700,
                ppid=1,
                pcpu=0,
                start_time=dt.datetime.now(dt.timezone.utc),
                command=f"Chromium --user-data-dir={active_profile}",
            )

            profiles = watchdog.discover_stale_profile_dirs(
                [proc],
                env={"TMPDIR": str(root)},
                roots=[root],
            )

            self.assertEqual(profiles, [stale_profile])


class CommandTests(unittest.TestCase):
    def test_runtime_paths_stay_inside_repository(self):
        root = Path(__file__).resolve().parents[1]

        self.assertTrue(watchdog.STATE_PATH.is_relative_to(root))
        self.assertTrue(watchdog.LOG_PATH.is_relative_to(root))
        self.assertTrue(watchdog.DEFAULT_LAUNCH_AGENT_DIR.is_relative_to(root))

    def test_run_command_decodes_non_utf8_output_with_replacement(self):
        completed = mock.Mock()
        completed.stdout = b"CPU usage: 1.0% user\xe8 99.0% idle\n"

        with mock.patch("src.watchdog.subprocess.run", return_value=completed):
            output = watchdog.run_command(["__codex_watchdog_dummy__"])

        self.assertIn("CPU usage", output)
        self.assertIn("\ufffd", output)

    def test_install_writes_hourly_cpu_guard_launch_agent(self):
        with tempfile.TemporaryDirectory() as td:
            launch_dir = Path(td)

            with (
                mock.patch("src.watchdog.DEFAULT_LAUNCH_AGENT_DIR", launch_dir),
                mock.patch("src.watchdog.ensure_dirs"),
                mock.patch("src.watchdog.resolve_python", return_value="/usr/bin/python3"),
                mock.patch("src.watchdog.write_launch_agent") as write_launch_agent,
                mock.patch("builtins.print"),
            ):
                watchdog.install()

        self.assertEqual(write_launch_agent.call_args_list[0].args[3], 3600)
        self.assertEqual(write_launch_agent.call_args_list[1].args[3], 21600)

    def test_scan_dry_run_outputs_candidate_and_excluded_lines(self):
        now = dt.datetime.now(dt.timezone.utc)
        procs = [
            watchdog.ProcessInfo(
                pid=601,
                ppid=1,
                pcpu=100,
                start_time=now - dt.timedelta(hours=3),
                command="Chromium --remote-debugging-port=9222 --user-data-dir=/tmp/playwright_chromiumdev_profile-a",
            ),
            watchdog.ProcessInfo(
                pid=602,
                ppid=1,
                pcpu=1,
                start_time=now,
                command="/Applications/Codex.app/Contents/MacOS/Codex",
            ),
        ]

        lines = watchdog.format_scan_lines(procs, dry_run=True, verbose=True, now=now)

        self.assertIn("candidate pid=601", "\n".join(lines))
        self.assertIn("action=would_term", "\n".join(lines))
        self.assertIn("excluded  pid=602", "\n".join(lines))
        self.assertIn("action=none", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
