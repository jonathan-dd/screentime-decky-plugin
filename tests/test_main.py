"""Unit tests for the ScreenTime backend (state machine, detector, PIN, bridge)."""

import asyncio
import importlib.util
import logging
import os
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeDecky(types.ModuleType):
    def __init__(self):
        super().__init__("decky")
        self.logger = logging.getLogger("screentime-test")
        self.events = []
        self.DECKY_PLUGIN_SETTINGS_DIR = tempfile.mkdtemp(prefix="st-settings-")
        self.DECKY_PLUGIN_RUNTIME_DIR = tempfile.mkdtemp(prefix="st-runtime-")
        self.DECKY_HOME = tempfile.mkdtemp(prefix="st-home-")

    async def emit(self, event, *args):
        self.events.append((event, args))


fake_decky = FakeDecky()
sys.modules.setdefault("decky", fake_decky)

spec = importlib.util.spec_from_file_location(
    "screentime_main", os.path.join(ROOT, "main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules["screentime_main"] = main
spec.loader.exec_module(main)


SETTINGS_FAST = {
    "enabled": True,
    "daily_limit_min": 30,
    "session_min": 1,
    "break_min": 1,
    "warn_sec": 15,
}


class Sim:
    """Simulated clock + Tracker driven in one-second steps."""

    def __init__(self, settings=None, wall0=1_800_000_000.0):
        self.settings = dict(SETTINGS_FAST if settings is None else settings)
        self.wall = wall0
        self.mono = 1000.0
        self.tr = main.Tracker(self.settings, now_wall=wall0)
        self.tr._last_mono = self.mono
        self.out = None

    def step(self, game=True, seconds=1, appid="570060"):
        for _ in range(int(seconds)):
            self.wall += 1.0
            self.mono += 1.0
            self.out = self.tr.tick(self.wall, self.mono, game, appid)
        return self.out

    def suspend_and_wake(self, seconds, game=True, appid="570060"):
        """Simulate a device suspend: wall advances, monotonic does not."""
        self.wall += float(seconds)
        self.mono += 1.0
        self.out = self.tr.tick(self.wall, self.mono, game, appid)
        return self.out


class TrackerTests(unittest.TestCase):
    def test_break_after_session_limit(self):
        sim = Sim()
        toasts = []
        for _ in range(59):
            out = sim.step(game=True, seconds=1)
            toasts.extend(out.toasts)
        self.assertIsNone(out.enforce)
        self.assertEqual(sum(1 for t in toasts if t["code"] == "warn_session"), 1)
        out = sim.step(game=True, seconds=1)
        self.assertEqual(out.enforce, "break")
        self.assertAlmostEqual(sim.tr.break_until, sim.wall + 60.0, delta=1.0)
        self.assertEqual(sim.tr.session_s, 0.0)
        self.assertTrue(out.important)

    def test_sleep_counts_towards_break(self):
        sim = Sim()
        sim.step(seconds=60)
        self.assertEqual(sim.out.enforce, "break")
        # Woken manually after 61 s asleep: break is over, no more enforcement.
        out = sim.suspend_and_wake(61)
        self.assertIsNone(out.enforce)
        self.assertTrue(any(t["code"] == "break_over" for t in out.toasts))
        self.assertLessEqual(sim.tr.session_s, 1.0)
        self.assertAlmostEqual(sim.tr.played_s, 60.0, delta=2.0)

    def test_sleep_does_not_count_as_play_time(self):
        sim = Sim()
        sim.step(seconds=30)
        before = sim.tr.played_s
        sim.suspend_and_wake(600)
        self.assertAlmostEqual(sim.tr.played_s, before, delta=1.0)
        self.assertLess(sim.tr.played_s, 40.0)

    def test_early_wake_keeps_break_active(self):
        sim = Sim()
        sim.step(seconds=60)
        self.assertEqual(sim.out.enforce, "break")
        out = sim.suspend_and_wake(20)
        self.assertEqual(out.enforce, "break")
        self.assertAlmostEqual(out.enforce_remaining_s, 40.0, delta=2.0)

    def test_break_enforced_without_game(self):
        sim = Sim()
        sim.step(seconds=60)
        self.assertEqual(sim.out.enforce, "break")
        # Quitting the game does not cancel a break that already started.
        out = sim.step(game=False, seconds=10)
        self.assertEqual(out.enforce, "break")
        self.assertTrue(sim.tr.is_breaking(sim.wall))
        toasts = []
        for _ in range(55):
            out = sim.step(game=False, seconds=1)
            toasts.extend(out.toasts)
        self.assertIsNone(out.enforce)
        self.assertTrue(any(t["code"] == "break_over" for t in toasts))

    def test_session_resets_after_long_gap(self):
        sim = Sim()
        sim.step(seconds=30)
        self.assertGreater(sim.tr.session_s, 29.0)
        sim.step(game=False, seconds=61)
        self.assertEqual(sim.tr.session_s, 0.0)
        out = sim.step(game=True, seconds=59)
        self.assertIsNone(out.enforce)
        out = sim.step(game=True, seconds=1)
        self.assertEqual(out.enforce, "break")

    def test_short_gap_keeps_session(self):
        sim = Sim()
        sim.step(seconds=40)
        sim.step(game=False, seconds=20)
        self.assertGreater(sim.tr.session_s, 35.0)
        out = sim.step(game=True, seconds=19)
        self.assertIsNone(out.enforce)
        out = sim.step(game=True, seconds=1)
        self.assertEqual(out.enforce, "break")

    def test_daily_warning_and_lock(self):
        settings = dict(SETTINGS_FAST)
        settings.update({"daily_limit_min": 2, "session_min": 10, "break_min": 1})
        sim = Sim(settings)
        out = sim.step(seconds=105)
        self.assertIsNone(out.enforce)
        self.assertTrue(any(t["code"] == "warn_daily" for t in out.toasts))
        self.assertEqual(sim.tr.played_s, 105.0)
        out = sim.step(seconds=15)
        self.assertEqual(out.enforce, "locked")
        self.assertGreater(out.enforce_remaining_s, 0.0)
        self.assertTrue(sim.tr.is_locked())
        # Locked even without a game running.
        out = sim.step(game=False, seconds=5)
        self.assertEqual(out.enforce, "locked")
        # Waking after midnight lifts the lock and resets the day.
        sim.wall = main.next_midnight(sim.wall) + 5.0
        sim.mono += 1.0
        out = sim.tr.tick(sim.wall, sim.mono, False)
        self.assertIsNone(out.enforce)
        self.assertEqual(sim.tr.played_s, 0.0)
        self.assertTrue(out.important)

    def test_daily_limit_beats_break(self):
        settings = dict(SETTINGS_FAST)
        settings.update({"daily_limit_min": 1, "session_min": 1, "break_min": 1})
        sim = Sim(settings)
        out = sim.step(seconds=60)
        self.assertEqual(out.enforce, "locked")
        self.assertEqual(sim.tr.break_until, 0.0)

    def test_disable_clears_break_and_stops_counting(self):
        sim = Sim()
        sim.step(seconds=60)
        self.assertTrue(sim.tr.is_breaking(sim.wall))
        sim.tr.settings["enabled"] = False
        out = sim.step(seconds=1)
        self.assertIsNone(out.enforce)
        self.assertEqual(sim.tr.break_until, 0.0)
        played = sim.tr.played_s
        sim.step(seconds=10)
        self.assertAlmostEqual(sim.tr.played_s, played, delta=0.1)
        # Re-enabling starts fresh with no break.
        sim.tr.settings["enabled"] = True
        out = sim.step(seconds=1)
        self.assertIsNone(out.enforce)
        self.assertEqual(sim.tr.session_s, 1.0)

    def test_warning_shown_only_once_per_session(self):
        sim = Sim()
        toasts = []
        for _ in range(59):
            out = sim.step(seconds=1)
            toasts.extend(out.toasts)
        self.assertEqual(sum(1 for t in toasts if t["code"] == "warn_session"), 1)

    def test_warn_sec_is_clamped_to_half_the_phase(self):
        settings = dict(SETTINGS_FAST)
        settings.update({"session_min": 5, "break_min": 5, "warn_sec": 300})
        sim = Sim(settings)
        out = sim.step(seconds=1)
        self.assertFalse(any(t["code"] == "warn_session" for t in out.toasts))
        toasts = []
        for _ in range(148):
            out = sim.step(seconds=1)
            toasts.extend(out.toasts)
        self.assertEqual(toasts, [])  # 149 s: half of 5 min not reached yet
        out = sim.step(seconds=1)
        self.assertTrue(any(t["code"] == "warn_session" for t in out.toasts))

    def test_persistence_roundtrip(self):
        sim = Sim()
        sim.step(seconds=42)
        data = sim.tr.to_dict()
        restored = main.Tracker(dict(SETTINGS_FAST), now_wall=sim.wall)
        restored.restore(data, sim.wall)
        self.assertAlmostEqual(restored.played_s, 42.0, delta=0.01)
        self.assertAlmostEqual(restored.session_s, 42.0, delta=0.01)
        self.assertEqual(restored.day, sim.tr.day)

    def test_restore_next_day_resets_played(self):
        sim = Sim()
        sim.step(seconds=42)
        data = sim.tr.to_dict()
        next_day = main.next_midnight(sim.wall) + 60
        restored = main.Tracker(dict(SETTINGS_FAST), now_wall=next_day)
        restored.restore(data, next_day)
        self.assertEqual(restored.played_s, 0.0)
        self.assertEqual(restored.session_s, 0.0)

    def test_restore_keeps_active_break(self):
        sim = Sim()
        sim.step(seconds=60)
        data = sim.tr.to_dict()
        later = sim.wall + 30
        restored = main.Tracker(dict(SETTINGS_FAST), now_wall=later)
        restored.restore(data, later)
        self.assertGreater(restored.break_until, later)

    def test_garbage_state_is_ignored(self):
        tr = main.Tracker(dict(SETTINGS_FAST), now_wall=1000.0)
        tr.restore({"day": "2020-01-01", "played_s": "x",
                    "break_until": float("nan")}, 1000.0)
        self.assertEqual(tr.played_s, 0.0)
        self.assertEqual(tr.break_until, 0.0)

    def test_absurd_state_is_bounded(self):
        now = 1_800_000_000.0
        tr = main.Tracker(dict(SETTINGS_FAST), now_wall=now)
        tr.restore({
            "day": main.local_day(now),
            "played_s": 10 ** 400,
            "session_s": 1e100,
            "last_play_wall": now + 10 ** 9,
            "break_until": now + 10 ** 9,
        }, now)
        self.assertEqual(tr.played_s, 0.0)
        self.assertEqual(tr.session_s, 7.0 * 24.0 * 3600.0)
        self.assertEqual(tr.last_play_wall, now)
        self.assertEqual(tr.break_until, 0.0)


class SettingsTests(unittest.TestCase):
    def test_sanitize_clamps_and_defaults(self):
        s = main.sanitize_settings({
            "enabled": False,
            "daily_limit_min": 9999,
            "session_min": 1,
            "break_min": "abc",
            "warn_sec": float("nan"),
            "unknown": 5,
        })
        self.assertFalse(s["enabled"])
        self.assertEqual(s["daily_limit_min"], 480)
        self.assertEqual(s["session_min"], 5)
        self.assertEqual(s["break_min"], 20)
        self.assertEqual(s["warn_sec"], 60)
        self.assertNotIn("unknown", s)

    def test_sanitize_keeps_base_for_missing_keys(self):
        base = main.sanitize_settings({"daily_limit_min": 150})
        s = main.sanitize_settings({"session_min": 25}, base=base)
        self.assertEqual(s["daily_limit_min"], 150)
        self.assertEqual(s["session_min"], 25)

    def test_enabled_strings_are_parsed_strictly(self):
        self.assertFalse(main.sanitize_settings({"enabled": "false"})["enabled"])
        self.assertTrue(main.sanitize_settings({"enabled": "TRUE"})["enabled"])
        base = main.sanitize_settings({"enabled": True})
        self.assertTrue(main.sanitize_settings({"enabled": 0}, base=base)["enabled"])
        self.assertTrue(main.sanitize_settings({"enabled": "0"}, base=base)["enabled"])

    def test_huge_numbers_do_not_crash(self):
        s = main.sanitize_settings({"session_min": 10 ** 400})
        self.assertEqual(s["session_min"], 20)
        self.assertEqual(main.clamp_int(float("inf"), 1, 10, 5), 5)

    def test_next_midnight(self):
        ts = 1_800_000_000.0
        mid = main.next_midnight(ts)
        self.assertGreater(mid, ts)
        self.assertNotEqual(main.local_day(mid), main.local_day(ts))
        self.assertLess(mid - ts, 26 * 3600)


class DetectorTests(unittest.TestCase):
    def _make_proc(self):
        root = tempfile.mkdtemp(prefix="st-proc-")
        return root

    def _write(self, root, pid, name, data):
        path = os.path.join(root, str(pid))
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, name), "wb") as handle:
            handle.write(data)

    def test_scope_detection(self):
        root = self._make_proc()
        self._write(root, 42, "cgroup",
                    b"0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                    b"app-steam-app570060-77.scope\n")
        detector = main.GameDetector(proc_root=root)
        self.assertEqual(detector.detect(), "570060")
        # Cached detection keeps working.
        self.assertEqual(detector.detect(), "570060")

    def test_scope_ignores_appid_zero(self):
        root = self._make_proc()
        self._write(root, 42, "cgroup", b"0::/app-steam-app0-77.scope\n")
        self.assertIsNone(main.GameDetector(proc_root=root).detect())

    def test_reaper_fallback(self):
        root = self._make_proc()
        self._write(root, 100, "cmdline",
                    b"/home/deck/.local/share/Steam/ubuntu12_32/reaper\x00"
                    b"SteamLaunch\x00AppId=12345\x00--\x00")
        self.assertEqual(main.GameDetector(proc_root=root).detect(), "12345")

    def test_plain_process_is_not_a_game(self):
        root = self._make_proc()
        self._write(root, 100, "cmdline", b"/usr/bin/bash\x00-c\x00sleep\x0010\x00")
        self._write(root, 101, "cmdline", b"/usr/lib/steam/steamwebhelper\x00")
        self.assertIsNone(main.GameDetector(proc_root=root).detect())

    def test_dead_cached_pid_triggers_rescan(self):
        root = self._make_proc()
        self._write(root, 42, "cgroup", b"0::/app-steam-app111-42.scope\n")
        detector = main.GameDetector(proc_root=root)
        self.assertEqual(detector.detect(), "111")
        import shutil
        shutil.rmtree(os.path.join(root, "42"))
        self._write(root, 43, "cgroup", b"0::/app-steam-app222-43.scope\n")
        self.assertEqual(detector.detect(), "222")

    def test_idle_scans_are_throttled(self):
        root = self._make_proc()
        clock = {"mono": 100.0}
        detector = main.GameDetector(proc_root=root, idle_interval_s=2.0,
                                     mono_fn=lambda: clock["mono"])
        self.assertIsNone(detector.detect())
        self._write(root, 42, "cgroup", b"0::/app-steam-app333-42.scope\n")
        # Same monotonic time: idle throttle skips the scan.
        self.assertIsNone(detector.detect())
        clock["mono"] += 2.0
        self.assertEqual(detector.detect(), "333")


class PinTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="st-pin-")
        self.path = os.path.join(self.dir, "pin.json")
        self.now = 10_000.0
        self.pin = main.PinManager(self.path, now_fn=lambda: self.now)

    def test_setup_and_validation(self):
        for bad in ("123", "1234567", "12ab", "", None, 1234):
            self.assertFalse(self.pin.setup(bad))
        self.assertFalse(self.pin.has_pin())
        self.assertTrue(self.pin.setup("1234"))
        self.assertTrue(self.pin.has_pin())
        # Cannot set up twice.
        self.assertFalse(self.pin.setup("9999"))

    def test_unlock_and_gating(self):
        self.pin.setup("1234")
        self.pin.lock()
        self.assertFalse(self.pin.can_change())
        self.assertFalse(self.pin.unlock("0000"))
        self.assertTrue(self.pin.unlock("1234"))
        self.assertTrue(self.pin.can_change())
        self.now += main.UNLOCK_WINDOW_S + 1
        self.assertFalse(self.pin.can_change())

    def test_rate_limit(self):
        self.pin.setup("1234")
        self.pin.lock()
        for _ in range(main.MAX_FAILED_UNLOCK):
            self.assertFalse(self.pin.unlock("0000"))
        # Locked out: even the correct PIN fails now.
        self.assertFalse(self.pin.unlock("1234"))
        self.now += main.LOCKOUT_S + 1
        self.assertTrue(self.pin.unlock("1234"))

    def test_change_and_remove(self):
        self.pin.setup("1234")
        self.pin.lock()
        self.assertFalse(self.pin.change("5678"))
        self.assertFalse(self.pin.remove())
        self.assertTrue(self.pin.unlock("1234"))
        self.assertFalse(self.pin.change("12"))
        self.assertTrue(self.pin.change("5678"))
        self.assertFalse(self.pin.verify("1234"))
        self.assertTrue(self.pin.verify("5678"))
        self.assertTrue(self.pin.remove())
        self.assertFalse(self.pin.has_pin())
        self.assertTrue(self.pin.can_change())

    def test_wrong_pin_does_not_advance_window(self):
        self.pin.setup("1234")
        self.pin.lock()
        self.assertFalse(self.pin.unlock("0000"))
        self.assertFalse(self.pin.unlocked())

    def test_ascii_digits_only(self):
        for pin in ("１２３４", "١٢٣٤", "12²4", "12 34", "12\n34", "٢٠٢٤"):
            self.assertFalse(main.PinManager.valid_pin(pin))
        self.assertTrue(main.PinManager.valid_pin("0042"))


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.old_settings_dir = fake_decky.DECKY_PLUGIN_SETTINGS_DIR
        self.old_runtime_dir = fake_decky.DECKY_PLUGIN_RUNTIME_DIR
        fake_decky.DECKY_PLUGIN_SETTINGS_DIR = tempfile.mkdtemp(prefix="st-ps-")
        fake_decky.DECKY_PLUGIN_RUNTIME_DIR = tempfile.mkdtemp(prefix="st-pr-")
        fake_decky.events = []
        self.plugin = main.Plugin()
        self.plugin._load_settings()
        self.plugin.tracker = main.Tracker(self.plugin.settings, now_wall=1_800_000_000.0)
        self.plugin.pin = main.PinManager(self.plugin._pin_path())

    def tearDown(self):
        fake_decky.DECKY_PLUGIN_SETTINGS_DIR = self.old_settings_dir
        fake_decky.DECKY_PLUGIN_RUNTIME_DIR = self.old_runtime_dir

    def run_async(self, coro):
        return asyncio.run(coro)

    def test_get_state_shape(self):
        state = self.run_async(self.plugin.get_state())
        for key in ("enabled", "state", "played_today_s", "session_remaining_s",
                    "break_remaining_s", "pin_set", "unlocked", "suspend_in_flight"):
            self.assertIn(key, state)
        self.assertEqual(state["state"], "idle")
        self.assertFalse(state["pin_set"])

    def test_settings_and_enabled_roundtrip(self):
        self.assertTrue(self.run_async(self.plugin.set_settings({"session_min": 25})))
        self.assertEqual(self.plugin.settings["session_min"], 25)
        # Clamped server-side.
        self.assertTrue(self.run_async(self.plugin.set_settings({"session_min": 999})))
        self.assertEqual(self.plugin.settings["session_min"], 120)
        self.assertTrue(self.run_async(self.plugin.set_enabled(False)))
        self.assertFalse(self.plugin.settings["enabled"])
        state = self.run_async(self.plugin.get_state())
        self.assertFalse(state["enabled"])

    def test_pin_protects_settings_and_toggle(self):
        self.assertTrue(self.run_async(self.plugin.setup_pin("2468")))
        self.run_async(self.plugin.lock())
        self.assertFalse(self.run_async(self.plugin.set_enabled(False)))
        self.assertFalse(self.run_async(self.plugin.set_settings({"session_min": 10})))
        self.assertFalse(self.run_async(self.plugin.unlock("0000")))
        self.assertTrue(self.run_async(self.plugin.unlock("2468")))
        self.assertTrue(self.run_async(self.plugin.set_enabled(False)))
        self.assertTrue(self.run_async(self.plugin.change_pin("1357")))
        self.assertTrue(self.run_async(self.plugin.remove_pin()))
        self.assertFalse(self.plugin.pin.has_pin())

    def test_garbage_patch_is_safe(self):
        self.assertTrue(self.run_async(self.plugin.set_settings({"unknown": 1})))
        self.assertFalse(self.run_async(self.plugin.set_settings("nope")))
        before = dict(self.plugin.settings)
        self.run_async(self.plugin.set_settings({"session_min": "junk"}))
        self.assertEqual(self.plugin.settings["session_min"], before["session_min"])

    def test_decky_style_import_without_sys_modules(self):
        # Decky's SandboxedPlugin exec_module()s main.py as "_" without
        # registering it in sys.modules. A module that relies on being in
        # sys.modules (e.g. @dataclass with postponed annotations) would fail
        # to import and leave the plugin frontend stuck on "Lade Status ...".
        spec = importlib.util.spec_from_file_location(
            "_decky_import_test", os.path.join(ROOT, "main.py"))
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(hasattr(module, "Plugin"))
        instance = module.Plugin()
        self.assertTrue(hasattr(instance, "get_state"))

    def test_enforce_arms_toast_then_suspends(self):
        plugin = self.plugin
        plugin.tracker.played_s = 0.0

        async def scenario():
            toasts = []

            async def fake_toast(title, body):
                toasts.append(body)

            plugin._emit_toast = fake_toast
            plugin._arm_kind = None
            plugin._arm_at = 0.0

            async def fake_suspend():
                plugin._suspend_called = True

            plugin._suspend_called = False
            plugin._suspend_once = fake_suspend

            await plugin._enforce("break", 1200.0, 1000.0)
            self.assertEqual(len(toasts), 1)
            self.assertFalse(plugin._suspend_called)

            await plugin._enforce("break", 1180.0, 1003.0)
            await asyncio.sleep(0)
            self.assertFalse(plugin._suspend_called)

            await plugin._enforce("break", 1179.0, 1004.5)
            await asyncio.sleep(0)
            self.assertTrue(plugin._suspend_called)

        self.run_async(scenario())

    def test_enforce_backoff_after_failure(self):
        plugin = self.plugin

        async def scenario():
            plugin._emit_toast = lambda title, body: asyncio.sleep(0)
            plugin._arm_kind = None
            plugin._arm_at = 0.0
            plugin._suspend_retry_at = 1300.0
            calls = []

            async def fake_suspend():
                calls.append(1)

            plugin._suspend_once = fake_suspend
            await plugin._enforce("locked", 100.0, 1200.0)
            self.assertEqual(calls, [])
            self.assertIsNone(plugin._arm_kind)

        self.run_async(scenario())

    def test_suspend_fallback_ignores_inhibitors_and_detects_sleep(self):
        plugin = self.plugin
        clock = {"wall": 10_000.0, "mono": 500.0}
        calls = []

        async def fake_systemctl(args):
            calls.append(list(args))
            if len(calls) == 1:
                return 1, "Operation inhibited by Steam"
            # Simulate a 20 minute suspend: wall advances, mono does not.
            clock["wall"] += 1200.0
            return 0, ""

        plugin._run_systemctl = fake_systemctl
        plugin._now = lambda: clock["wall"]
        plugin._mono = lambda: clock["mono"]
        plugin._maybe_persist = lambda *args, **kwargs: None
        self.run_async(plugin._suspend_once())
        self.assertEqual(calls, [["suspend"], ["suspend", "-i"]])
        self.assertEqual(plugin._suspend_retry_at, 0.0)
        self.assertEqual(plugin._last_suspend_error, "")
        self.assertFalse(plugin._suspend_in_flight)

    def test_suspend_failure_sets_backoff(self):
        plugin = self.plugin
        clock = {"wall": 20_000.0, "mono": 600.0}

        async def fake_systemctl(args):
            return 1, "No such device"

        plugin._run_systemctl = fake_systemctl
        plugin._now = lambda: clock["wall"]
        plugin._mono = lambda: clock["mono"]
        plugin._maybe_persist = lambda *args, **kwargs: None
        self.run_async(plugin._suspend_once())
        self.assertAlmostEqual(plugin._suspend_retry_at,
                              clock["wall"] + main.SUSPEND_RETRY_S)
        self.assertIn("No such device", plugin._last_suspend_error)
        self.assertFalse(plugin._suspend_in_flight)

    def test_state_hides_lock_when_disabled(self):
        plugin = self.plugin
        plugin.tracker.played_s = plugin.tracker.daily_limit_s() + 1
        state = self.run_async(plugin.get_state())
        self.assertEqual(state["state"], "locked")
        plugin.settings["enabled"] = False
        plugin.tracker.settings["enabled"] = False
        state = self.run_async(plugin.get_state())
        self.assertEqual(state["state"], "idle")

    def test_quick_wake_counts_as_successful_suspend(self):
        plugin = self.plugin
        clock = {"wall": 30_000.0, "mono": 700.0}

        async def fake_systemctl(args):
            # Device really slept, but user woke it after 2 seconds.
            clock["wall"] += 2.0
            clock["mono"] += 0.2
            return 0, ""

        plugin._run_systemctl = fake_systemctl
        plugin._now = lambda: clock["wall"]
        plugin._mono = lambda: clock["mono"]
        plugin._maybe_persist = lambda *args, **kwargs: None
        self.run_async(plugin._suspend_once())
        self.assertEqual(plugin._suspend_retry_at, 0.0)
        self.assertEqual(plugin._last_suspend_error, "")

    def test_systemctl_timeout_is_bounded_and_kills_child(self):
        plugin = self.plugin
        script_dir = tempfile.mkdtemp(prefix="st-bin-")
        script = os.path.join(script_dir, "fake-systemctl")
        pid_file = os.path.join(script_dir, "pid")
        with open(script, "w") as handle:
            handle.write("#!/bin/sh\n"
                         "echo $$ > " + pid_file + "\n"
                         "sleep 30\n")
        os.chmod(script, 0o755)
        old_cmd = main.SYSTEMCTL
        old_timeout = main.SYSTEMCTL_TIMEOUT_S
        main.SYSTEMCTL = script
        main.SYSTEMCTL_TIMEOUT_S = 0.3
        try:
            rc, err = self.run_async(plugin._run_systemctl(["suspend"]))
        finally:
            main.SYSTEMCTL = old_cmd
            main.SYSTEMCTL_TIMEOUT_S = old_timeout
        self.assertIsNone(rc)
        self.assertIn("timed out", err)
        with open(pid_file) as handle:
            pid = int(handle.read().strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_settings_change_resets_warning_flags(self):
        plugin = self.plugin
        plugin.tracker.session_warned = True
        plugin.tracker.daily_warned = True
        self.assertTrue(self.run_async(plugin.set_settings({"session_min": 25})))
        self.assertFalse(plugin.tracker.session_warned)
        self.assertTrue(plugin.tracker.daily_warned)
        self.assertTrue(self.run_async(plugin.set_settings({"daily_limit_min": 150})))
        self.assertFalse(plugin.tracker.daily_warned)
        plugin.tracker.session_warned = True
        self.assertTrue(self.run_async(plugin.set_settings({"warn_sec": 120})))
        self.assertFalse(plugin.tracker.session_warned)

    def test_suspend_error_cleared_when_enforcement_ends(self):
        plugin = self.plugin
        plugin._last_suspend_error = "boom"
        clock = {"wall": 40_000.0, "mono": 800.0}
        plugin._now = lambda: clock["wall"]
        plugin._mono = lambda: clock["mono"]
        plugin.tracker = main.Tracker(plugin.settings, now_wall=clock["wall"])
        plugin.tracker._last_mono = clock["mono"]

        class Detector:
            def detect(self):
                return None

        plugin.detector = Detector()
        plugin._maybe_persist = lambda *args, **kwargs: None

        async def scenario():
            clock["wall"] += 1.0
            clock["mono"] += 1.0
            await plugin._tick_once()
            self.assertEqual(plugin._last_suspend_error, "")

        self.run_async(scenario())


class IntegrationTests(unittest.TestCase):
    """Drives Plugin._tick_once with fake clock, detector and suspend."""

    class Clock:
        def __init__(self, wall, mono=1000.0):
            self.wall = wall
            self.mono = mono

        def now(self):
            return self.wall

    def setUp(self):
        self.old_settings_dir = fake_decky.DECKY_PLUGIN_SETTINGS_DIR
        self.old_runtime_dir = fake_decky.DECKY_PLUGIN_RUNTIME_DIR
        fake_decky.DECKY_PLUGIN_SETTINGS_DIR = tempfile.mkdtemp(prefix="st-is-")
        fake_decky.DECKY_PLUGIN_RUNTIME_DIR = tempfile.mkdtemp(prefix="st-ir-")
        fake_decky.events = []

    def tearDown(self):
        fake_decky.DECKY_PLUGIN_SETTINGS_DIR = self.old_settings_dir
        fake_decky.DECKY_PLUGIN_RUNTIME_DIR = self.old_runtime_dir

    def test_break_suspend_and_daily_lock_flow(self):
        import time
        wall0 = time.mktime((2027, 1, 15, 8, 0, 0, 0, 0, -1))
        clock = self.Clock(wall0)

        plugin = main.Plugin()
        plugin._load_settings()
        plugin.settings = main.sanitize_settings({
            "enabled": True,
            "session_min": 5,
            "break_min": 5,
            "daily_limit_min": 30,
            "warn_sec": 60,
        })
        plugin.tracker = main.Tracker(plugin.settings, now_wall=clock.wall)
        plugin.tracker._last_mono = clock.mono
        plugin.pin = main.PinManager(plugin._pin_path(), now_fn=clock.now)
        plugin._now = clock.now
        plugin._mono = lambda: clock.mono
        plugin._maybe_persist = lambda *args, **kwargs: None

        class Detector:
            appid = "570060"

            def detect(self):
                return self.appid

        plugin.detector = Detector()
        suspends = []
        break_suspends = {"count": 0}

        async def fake_systemctl(args):
            suspends.append(list(args))
            if plugin.tracker.break_until > clock.wall:
                break_suspends["count"] += 1
                if break_suspends["count"] == 1:
                    # User wakes the device manually after 60 s of the break:
                    # break time is not over yet, so it is suspended again.
                    clock.wall += 60.0
                    clock.mono += 0.5
                else:
                    # Next manual wake happens after the break has elapsed.
                    clock.mono += 0.5
                    clock.wall = plugin.tracker.break_until + 1.0
            else:
                # Daily lock: the user wakes the device after a few seconds.
                clock.wall += 10.0
                clock.mono += 0.5
            return 0, ""

        plugin._run_systemctl = fake_systemctl

        async def scenario():
            async def tick(dt=1.0):
                clock.wall += dt
                clock.mono += dt
                await plugin._tick_once()
                await asyncio.sleep(0)
                await asyncio.sleep(0)

            # 1) 5 minutes of play -> break; early wake -> suspended again,
            #    second wake after the break -> play continues.
            for _ in range(400):
                await tick()
                if len(suspends) >= 2:
                    break
            self.assertAlmostEqual(plugin.tracker.played_s, 300.0, delta=2.0)
            self.assertEqual(suspends, [["suspend"], ["suspend"]])
            self.assertLessEqual(plugin.tracker.break_until, clock.wall)
            self.assertEqual(break_suspends["count"], 2)

            # 2) Play on until the 30 minute daily limit locks the device.
            for _ in range(6000):
                if plugin.tracker.is_locked():
                    break
                await tick()
            self.assertTrue(plugin.tracker.is_locked())
            self.assertGreaterEqual(plugin.tracker.played_s, 1800.0)
            self.assertLess(plugin.tracker.played_s, 1803.0)

            # Lock suspends again after each wake.
            before = len(suspends)
            for _ in range(25):
                await tick()
            self.assertGreater(len(suspends), before)
            self.assertTrue(all(call == ["suspend"] for call in suspends[before:]))

            # Next day: the lock lifts and the daily counter resets.
            clock.mono += 1.0
            clock.wall = main.next_midnight(clock.wall) + 1.0
            await plugin._tick_once()
            self.assertFalse(plugin.tracker.is_locked())
            self.assertLess(plugin.tracker.played_s, 2.0)
            state = await plugin.get_state()
            self.assertIn(state["state"], ("idle", "playing"))

        asyncio.run(scenario())
        self.assertTrue(any(event == "screentime:toast" for event, _ in fake_decky.events))


if __name__ == "__main__":
    unittest.main(verbosity=2)