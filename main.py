"""ScreenTime v2 — Python backend for the Decky Loader plugin.

Tracks daily play time and enforces breaks by suspending the Steam Deck:

* Only time while a Steam-launched game is running counts as play time.
  Games are detected from the kernel (systemd scope ``app-steam-app<id>-`` in
  ``/proc/<pid>/cgroup`` and the Steam ``reaper`` launcher in
  ``/proc/<pid>/cmdline``), so the frontend/Steam UI is not needed and a
  restarted Steam UI cannot reset the timers.
* Play time is accumulated with ``time.monotonic()``, which excludes suspend
  time; breaks and the daily lock use wall-clock time (``time.time()``), so
  sleep counts towards them.
* A forced break suspends the device via ``systemctl suspend`` and arms the
  RTC wake alarm (``/sys/class/rtc/rtc0/wakealarm``) for the end of the break.
  If the device is woken early, a short toast is shown and it is suspended
  again after a few seconds.
* Reaching the daily limit locks the device until local midnight (suspend on
  every wake, no RTC wake alarm).
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import decky

PLUGIN_ID = "screentime"
TICK_S = 1.0
MAX_TICK_DELTA_S = 5.0
GRACE_S = 4.0            # awake time before a forced suspend (toast readable)
SUSPEND_RETRY_S = 20.0   # backoff when systemctl suspend fails
PERSIST_INTERVAL_S = 5.0
SLEPT_MIN_GAP_S = 5.0    # wall-clock minus monotonic gap => device slept

RTC_WAKEALARM = "/sys/class/rtc/rtc0/wakealarm"
SYSTEMCTL = shutil.which("systemctl") or "/usr/bin/systemctl"

PIN_MIN_LEN = 4
PIN_MAX_LEN = 6
PIN_ITERATIONS = 100_000
UNLOCK_WINDOW_S = 600.0
MAX_FAILED_UNLOCK = 5
LOCKOUT_S = 60.0

DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "daily_limit_min": 120,
    "session_min": 20,
    "break_min": 20,
    "warn_sec": 60,
}

SETTING_RANGES: Dict[str, tuple] = {
    "daily_limit_min": (30, 480),
    "session_min": (5, 120),
    "break_min": (5, 60),
    "warn_sec": (15, 300),
}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def local_day(ts: float) -> str:
    """Local calendar day (YYYY-MM-DD) for a unix timestamp."""
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def next_midnight(ts: float) -> float:
    """Unix timestamp of the next local midnight."""
    lt = time.localtime(ts)
    day = datetime.date(lt.tm_year, lt.tm_mon, lt.tm_mday) + datetime.timedelta(days=1)
    return time.mktime((day.year, day.month, day.day, 0, 0, 0, 0, 0, -1))


def clamp_int(raw: Any, lo: int, hi: int, fallback: int) -> int:
    """Clamp a numeric setting into [lo, hi]; nonsense keeps the fallback."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return int(fallback)
    if not math.isfinite(value):
        return int(fallback)
    return int(round(min(float(hi), max(float(lo), value))))


def sanitize_settings(raw: Any, base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Merge raw settings over base/defaults, clamping every known key."""
    out: Dict[str, Any] = dict(DEFAULT_SETTINGS if base is None else base)
    if not isinstance(raw, dict):
        return out
    if "enabled" in raw:
        out["enabled"] = bool(raw["enabled"])
    for key, (lo, hi) in SETTING_RANGES.items():
        if key in raw:
            fallback = out.get(key, DEFAULT_SETTINGS[key])
            out[key] = clamp_int(raw[key], lo, hi, int(fallback))
    return out


def _finite_nonneg(value: Any, fallback: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(number) or number < 0.0:
        return fallback
    return number


def atomic_write_json(path: str, data: Any) -> bool:
    """Write JSON atomically (tmp + os.replace). Returns False on OSError."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
        return True
    except OSError:
        decky.logger.exception("ScreenTime: could not write %s", path)
        return False


def read_json(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------
# Game detection (kernel based, independent of the Steam UI)
# --------------------------------------------------------------------------

class GameDetector:
    """Detects a running Steam-launched game from /proc.

    Primary signal: Steam puts each game in a systemd user scope named
    ``app-steam-app<appid>-<reaperpid>.scope``; the scope shows up in
    ``/proc/<pid>/cgroup`` of every process in it. Fallback (used on desktop
    sessions where Steam may not create scopes): the per-game ``reaper``
    process with ``AppId=<n>`` on its command line.
    """

    _SCOPE_RE = re.compile(rb"app-steam-app(\d+)-")
    _APPID_ARG_RE = re.compile(rb"^AppId=(\d+)$")

    def __init__(self, proc_root: str = "/proc"):
        self.proc_root = proc_root
        self._cache: Optional[Dict[str, Any]] = None

    def detect(self) -> Optional[str]:
        """Return the running Steam AppID (string) or None."""
        if self._cache and self._still_alive(self._cache):
            return self._cache["appid"]
        self._cache = None
        found = self._scan_scopes() or self._scan_reapers()
        if found:
            self._cache = found
            return found["appid"]
        return None

    def _still_alive(self, cached: Dict[str, Any]) -> bool:
        pid = cached["pid"]
        try:
            if cached["source"] == "scope":
                with open(os.path.join(self.proc_root, str(pid), "cgroup"), "rb") as handle:
                    data = handle.read()
                match = self._SCOPE_RE.search(data)
                return bool(match and match.group(1).decode() == cached["appid"])
            with open(os.path.join(self.proc_root, str(pid), "cmdline"), "rb") as handle:
                data = handle.read()
            return self._reaper_appid(data) == cached["appid"]
        except OSError:
            return False

    @staticmethod
    def _pid_dirs(proc_root: str) -> List[str]:
        try:
            entries = list(os.scandir(proc_root))
        except OSError:
            return []
        return [entry.path for entry in entries if entry.name.isdigit()]

    def _scan_scopes(self) -> Optional[Dict[str, Any]]:
        for pid_dir in self._pid_dirs(self.proc_root):
            try:
                with open(os.path.join(pid_dir, "cgroup"), "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            match = self._SCOPE_RE.search(data)
            if not match:
                continue
            appid = match.group(1).decode()
            if appid in ("0", "1"):
                continue
            return {"appid": appid, "pid": os.path.basename(pid_dir), "source": "scope"}
        return None

    def _scan_reapers(self) -> Optional[Dict[str, Any]]:
        for pid_dir in self._pid_dirs(self.proc_root):
            try:
                with open(os.path.join(pid_dir, "cmdline"), "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            appid = self._reaper_appid(data)
            if appid and appid not in ("0", "1"):
                return {"appid": appid, "pid": os.path.basename(pid_dir), "source": "reaper"}
        return None

    @classmethod
    def _reaper_appid(cls, cmdline: bytes) -> Optional[str]:
        if not cmdline:
            return None
        argv = cmdline.split(b"\x00")
        if not argv or os.path.basename(argv[0]) != b"reaper":
            return None
        for arg in argv[1:]:
            match = cls._APPID_ARG_RE.match(arg)
            if match:
                return match.group(1).decode()
        return None


# --------------------------------------------------------------------------
# PIN protection
# --------------------------------------------------------------------------

class PinManager:
    """Optional 4-6 digit PIN protecting settings and the enable toggle."""

    def __init__(self, path: str, now_fn=time.time):
        self.path = path
        self._now = now_fn
        self.unlocked_until = 0.0
        self.failed = 0
        self.lockout_until = 0.0

    @staticmethod
    def valid_pin(pin: Any) -> bool:
        return (
            isinstance(pin, str)
            and PIN_MIN_LEN <= len(pin) <= PIN_MAX_LEN
            and pin.isdigit()
        )

    def _load(self) -> Optional[Dict[str, Any]]:
        data = read_json(self.path)
        if not isinstance(data, dict):
            return None
        if not data.get("salt_b64") or not data.get("hash_b64"):
            return None
        return data

    def _hash(self, pin: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, PIN_ITERATIONS)

    def _record(self, pin: str) -> Dict[str, Any]:
        salt = os.urandom(16)
        return {
            "salt_b64": base64.b64encode(salt).decode("ascii"),
            "hash_b64": base64.b64encode(self._hash(pin, salt)).decode("ascii"),
            "iterations": PIN_ITERATIONS,
            "created_at": self._now(),
        }

    def _write(self, record: Dict[str, Any]) -> bool:
        return atomic_write_json(self.path, record)

    def has_pin(self) -> bool:
        return self._load() is not None

    def unlocked(self) -> bool:
        return self._now() < self.unlocked_until

    def can_change(self) -> bool:
        """Settings may be changed when no PIN exists or the window is open."""
        return (not self.has_pin()) or self.unlocked()

    def touch(self) -> None:
        if self.has_pin() and self.unlocked():
            self.unlocked_until = self._now() + UNLOCK_WINDOW_S

    def setup(self, pin: Any) -> bool:
        if self.has_pin() or not self.valid_pin(pin):
            return False
        if not self._write(self._record(pin)):
            return False
        self.unlocked_until = self._now() + UNLOCK_WINDOW_S
        return True

    def verify(self, pin: Any) -> bool:
        if not isinstance(pin, str):
            return False
        record = self._load()
        if record is None:
            return False
        try:
            salt = base64.b64decode(record["salt_b64"])
            expected = base64.b64decode(record["hash_b64"])
        except (KeyError, TypeError, ValueError):
            return False
        return hmac.compare_digest(self._hash(pin, salt), expected)

    def unlock(self, pin: Any) -> bool:
        now = self._now()
        if now < self.lockout_until:
            return False
        if not self.verify(pin):
            self.failed += 1
            if self.failed >= MAX_FAILED_UNLOCK:
                self.lockout_until = now + LOCKOUT_S
                self.failed = 0
            return False
        self.failed = 0
        self.unlocked_until = now + UNLOCK_WINDOW_S
        return True

    def lock(self) -> None:
        self.unlocked_until = 0.0

    def change(self, new_pin: Any) -> bool:
        if not self.has_pin() or not self.unlocked() or not self.valid_pin(new_pin):
            return False
        if not self._write(self._record(new_pin)):
            return False
        self.touch()
        return True

    def remove(self) -> bool:
        if not self.has_pin() or not self.unlocked():
            return False
        try:
            os.remove(self.path)
        except OSError:
            decky.logger.exception("ScreenTime: could not remove PIN file")
            return False
        self.locked_reset()
        return True

    def locked_reset(self) -> None:
        self.unlocked_until = 0.0
        self.failed = 0
        self.lockout_until = 0.0

    def status(self) -> Dict[str, Any]:
        now = self._now()
        return {
            "pin_set": self.has_pin(),
            "unlocked": self.unlocked(),
            "lockout_remaining_s": round(max(0.0, self.lockout_until - now), 1),
        }


# --------------------------------------------------------------------------
# Pure state machine (no I/O except persistence helpers)
# --------------------------------------------------------------------------

@dataclass
class TickOutcome:
    enforce: Optional[str] = None          # "break" | "locked" | None
    enforce_remaining_s: float = 0.0
    toasts: List[Dict[str, Any]] = field(default_factory=list)
    clear_rtc: bool = False
    important: bool = False


class Tracker:
    """Timer state machine driven by a once-per-second tick."""

    def __init__(self, settings: Dict[str, Any], now_wall: Optional[float] = None):
        if now_wall is None:
            now_wall = time.time()
        self.settings: Dict[str, Any] = dict(settings)
        self.day: str = local_day(now_wall)
        self.played_s: float = 0.0
        self.session_s: float = 0.0
        self.last_play_wall: float = 0.0
        self.break_until: float = 0.0
        self.session_warned: bool = False
        self.daily_warned: bool = False
        self._last_mono: Optional[float] = None
        self._enabled_prev: bool = bool(self.settings.get("enabled", True))
        self.last_game: bool = False
        self.last_appid: Optional[str] = None

    # ---- settings shortcuts ----
    def _sec(self, key: str) -> float:
        return float(self.settings.get(key, DEFAULT_SETTINGS[key])) * 60.0

    def daily_limit_s(self) -> float:
        return self._sec("daily_limit_min")

    def session_limit_s(self) -> float:
        return self._sec("session_min")

    def break_s(self) -> float:
        return self._sec("break_min")

    def is_locked(self) -> bool:
        return self.played_s > 0 and self.played_s >= self.daily_limit_s()

    def is_breaking(self, now_wall: float) -> bool:
        return self.break_until > now_wall

    # ---- main tick ----
    def tick(self, now_wall: float, now_mono: float, game_running: bool,
             appid: Optional[str] = None) -> TickOutcome:
        out = TickOutcome()
        if self._last_mono is None:
            delta = 0.0
        else:
            delta = max(0.0, min(now_mono - self._last_mono, MAX_TICK_DELTA_S))
        self._last_mono = now_mono

        # Day rollover (local midnight): reset the daily budget and pause lock.
        day = local_day(now_wall)
        if day != self.day:
            self.day = day
            self.played_s = 0.0
            self.daily_warned = False
            out.important = True

        self.last_game = bool(game_running)
        self.last_appid = appid

        if not bool(self.settings.get("enabled", True)):
            if self._enabled_prev:
                # Plugin switched off: drop any active break/enforcement.
                self.break_until = 0.0
                self.session_s = 0.0
                self.last_play_wall = 0.0
                self.session_warned = False
                out.clear_rtc = True
                out.important = True
            self._enabled_prev = False
            return out
        if not self._enabled_prev:
            self._enabled_prev = True
            self.last_play_wall = 0.0
            out.important = True

        limit_s = self.daily_limit_s()
        session_s = self.session_limit_s()
        break_s = self.break_s()
        warn_s = float(self.settings.get("warn_sec", DEFAULT_SETTINGS["warn_sec"]))

        # Daily limit always wins.
        if self.is_locked():
            if self.break_until:
                self.break_until = 0.0
                out.clear_rtc = True
            if self.session_s or self.session_warned:
                self.session_s = 0.0
                self.session_warned = False
                out.important = True
            out.enforce = "locked"
            out.enforce_remaining_s = max(0.0, next_midnight(now_wall) - now_wall)
            out.important = True
            return out

        # Active forced break?
        if self.break_until > 0.0:
            if now_wall < self.break_until:
                if game_running:
                    out.enforce = "break"
                    out.enforce_remaining_s = max(0.0, self.break_until - now_wall)
                return out
            # Break is over.
            self.break_until = 0.0
            self.session_s = 0.0
            self.session_warned = False
            out.clear_rtc = True
            out.important = True
            out.toasts.append({"code": "break_over"})

        if not game_running:
            # No game: a gap of at least one full break counts as a break.
            if (self.session_s > 0.0 and self.last_play_wall > 0.0
                    and (now_wall - self.last_play_wall) >= break_s):
                self.session_s = 0.0
                self.session_warned = False
                out.important = True
            return out

        # Game running: the gap since the last tick with a game also counts.
        if (self.session_s > 0.0 and self.last_play_wall > 0.0
                and (now_wall - self.last_play_wall) >= break_s):
            self.session_s = 0.0
            self.session_warned = False
            out.important = True

        self.session_s += delta
        self.played_s += delta
        self.last_play_wall = now_wall

        if self.played_s >= limit_s:
            self.break_until = 0.0
            self.session_s = 0.0
            self.session_warned = False
            out.clear_rtc = True
            out.enforce = "locked"
            out.enforce_remaining_s = max(0.0, next_midnight(now_wall) - now_wall)
            out.important = True
            return out

        if self.session_s >= session_s:
            self.break_until = now_wall + break_s
            self.session_s = 0.0
            self.session_warned = False
            out.enforce = "break"
            out.enforce_remaining_s = break_s
            out.important = True
            return out

        if not self.session_warned and self.session_s >= session_s - warn_s:
            self.session_warned = True
            out.toasts.append({
                "code": "warn_session",
                "remaining_s": max(0.0, session_s - self.session_s),
            })
        if not self.daily_warned and self.played_s >= limit_s - warn_s:
            self.daily_warned = True
            out.toasts.append({
                "code": "warn_daily",
                "remaining_s": max(0.0, limit_s - self.played_s),
            })
        return out

    # ---- persistence ----
    def to_dict(self) -> Dict[str, Any]:
        return {
            "day": self.day,
            "played_s": round(self.played_s, 3),
            "session_s": round(self.session_s, 3),
            "last_play_wall": self.last_play_wall,
            "break_until": self.break_until,
            "session_warned": self.session_warned,
            "daily_warned": self.daily_warned,
        }

    def restore(self, data: Any, now_wall: float) -> None:
        if not isinstance(data, dict):
            return
        today = local_day(now_wall)
        saved_day = data.get("day")
        if saved_day == today:
            self.day = today
            self.played_s = _finite_nonneg(data.get("played_s"))
            self.session_s = _finite_nonneg(data.get("session_s"))
            self.last_play_wall = _finite_nonneg(data.get("last_play_wall"))
            self.session_warned = bool(data.get("session_warned", False))
            self.daily_warned = bool(data.get("daily_warned", False))
            break_until = _finite_nonneg(data.get("break_until"))
            self.break_until = break_until if break_until > now_wall else 0.0
        else:
            # Saved state belongs to an earlier day: keep only a break that is
            # still running across midnight.
            self.day = today
            self.played_s = 0.0
            self.session_s = 0.0
            self.last_play_wall = 0.0
            self.session_warned = False
            self.daily_warned = False
            break_until = _finite_nonneg(data.get("break_until"))
            self.break_until = break_until if break_until > now_wall else 0.0


# --------------------------------------------------------------------------
# Decky plugin bridge
# --------------------------------------------------------------------------

class Plugin:
    def __init__(self) -> None:
        self.settings: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.tracker: Optional[Tracker] = None
        self.pin: Optional[PinManager] = None
        self.detector = GameDetector()
        self._now = time.time
        self._mono = time.monotonic
        self._task: Optional[asyncio.Task] = None
        self._suspend_task: Optional[asyncio.Task] = None
        self._suspend_in_flight = False
        self._suspend_retry_at = 0.0
        self._arm_kind: Optional[str] = None
        self._arm_at = 0.0
        self._rtc_armed_epoch = 0
        self._last_persist_wall = 0.0
        self._last_suspend_error = ""
        self._game_appid: Optional[str] = None
        self._unloaded = False

    # ---- paths ----
    @staticmethod
    def _ensure_dir(path: str) -> str:
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            pass
        return path

    def _settings_dir(self) -> str:
        base = getattr(decky, "DECKY_PLUGIN_SETTINGS_DIR", "") or os.path.join(
            getattr(decky, "DECKY_HOME", "/tmp"), "settings", PLUGIN_ID)
        return self._ensure_dir(base)

    def _runtime_dir(self) -> str:
        base = getattr(decky, "DECKY_PLUGIN_RUNTIME_DIR", "") or os.path.join(
            getattr(decky, "DECKY_HOME", "/tmp"), "data", PLUGIN_ID)
        return self._ensure_dir(base)

    def _settings_path(self) -> str:
        return os.path.join(self._settings_dir(), "settings.json")

    def _state_path(self) -> str:
        return os.path.join(self._runtime_dir(), "state.json")

    def _pin_path(self) -> str:
        return os.path.join(self._settings_dir(), "pin.json")

    # ---- settings / state persistence ----
    def _load_settings(self) -> None:
        self.settings = sanitize_settings(read_json(self._settings_path()))
        atomic_write_json(self._settings_path(), self.settings)

    def _save_settings(self) -> None:
        atomic_write_json(self._settings_path(), self.settings)

    def _persist_state(self) -> None:
        if self.tracker is None:
            return
        atomic_write_json(self._state_path(), self.tracker.to_dict())

    def _maybe_persist(self, now: float, force: bool = False) -> None:
        if force or (now - self._last_persist_wall) >= PERSIST_INTERVAL_S:
            self._persist_state()
            self._last_persist_wall = now

    # ---- RTC wake alarm ----
    def _arm_rtc(self, epoch: int) -> bool:
        epoch = int(epoch)
        if epoch <= time.time() + 10:
            return False
        try:
            with open(RTC_WAKEALARM, "w") as handle:
                handle.write("0\n")
            time.sleep(0.05)
            with open(RTC_WAKEALARM, "w") as handle:
                handle.write(f"{epoch}\n")
            self._rtc_armed_epoch = epoch
            decky.logger.info("ScreenTime: RTC wake armed for %s",
                              time.strftime("%H:%M:%S", time.localtime(epoch)))
            return True
        except OSError as exc:
            decky.logger.warning("ScreenTime: could not arm RTC wake alarm: %s", exc)
            return False

    def _clear_rtc(self) -> None:
        if not self._rtc_armed_epoch:
            return
        self._disarm_rtc_file()
        self._rtc_armed_epoch = 0

    @staticmethod
    def _disarm_rtc_file() -> None:
        try:
            with open(RTC_WAKEALARM, "w") as handle:
                handle.write("0\n")
        except OSError:
            pass

    # ---- toasts ----
    async def _emit_toast(self, title: str, body: str) -> None:
        try:
            await decky.emit("screentime:toast", {"title": title, "body": body})
        except Exception:
            decky.logger.exception("ScreenTime: could not emit toast")

    async def _emit_outcome_toasts(self, toasts: List[Dict[str, Any]]) -> None:
        for toast in toasts:
            code = toast.get("code")
            remaining = float(toast.get("remaining_s", 0.0) or 0.0)
            if code == "warn_session":
                secs = max(1, int(math.ceil(remaining)))
                if secs >= 60:
                    body = f"Pause in {max(1, int(math.ceil(secs / 60.0)))} Min."
                else:
                    body = f"Pause in {secs} Sekunden."
                await self._emit_toast("ScreenTime", body)
            elif code == "warn_daily":
                mins = max(1, int(math.ceil(remaining / 60.0)))
                await self._emit_toast("ScreenTime",
                                       f"Tageslimit fast erreicht — noch {mins} Min.")
            elif code == "break_over":
                await self._emit_toast("ScreenTime", "Pause vorbei. Weiter geht's.")

    # ---- suspend enforcement ----
    async def _enforce(self, kind: str, remaining_s: float, now: float) -> None:
        if self._suspend_in_flight:
            return
        if now < self._suspend_retry_at:
            return
        if self._arm_kind != kind:
            self._arm_kind = kind
            self._arm_at = now + GRACE_S
            if kind == "break":
                mins = max(1, int(math.ceil(remaining_s / 60.0)))
                await self._emit_toast(
                    "ScreenTime", f"Pause: {mins} Min. — Gerät wird gesperrt.")
            else:
                await self._emit_toast(
                    "ScreenTime", "Tageslimit erreicht — gesperrt bis 0:00.")
        if now >= self._arm_at and self._suspend_task is None:
            if kind == "break" and self.tracker is not None:
                self._arm_rtc(int(math.ceil(self.tracker.break_until)))
            self._suspend_task = asyncio.create_task(self._suspend_once())

    async def _run_systemctl(self, args: List[str]) -> tuple:
        proc = await asyncio.create_subprocess_exec(
            SYSTEMCTL, *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        err = (stderr or b"").decode("utf-8", "replace").strip()[:200]
        return proc.returncode, err

    async def _suspend_once(self) -> None:
        self._suspend_in_flight = True
        self._arm_kind = None
        self._arm_at = 0.0
        t0_wall = self._now()
        t0_mono = self._mono()
        rc: Optional[int] = None
        err = ""
        try:
            rc, err = await self._run_systemctl(["suspend"])
            if rc != 0:
                # A block inhibitor (e.g. a game or Steam download) must not
                # defeat the limit; -i ignores block inhibitors.
                rc2, err2 = await self._run_systemctl(["suspend", "-i"])
                if rc2 == 0:
                    rc, err = rc2, err2
                else:
                    err = (err or err2 or "systemctl suspend failed")[:200]
        except Exception as exc:  # noqa: BLE001 - must never kill the loop
            err = str(exc)[:200]
        t1_wall = self._now()
        t1_mono = self._mono()
        # While the system is suspended, the wall clock advances but
        # CLOCK_MONOTONIC does not.
        slept = ((t1_wall - t0_wall) - (t1_mono - t0_mono)) > SLEPT_MIN_GAP_S
        self._suspend_in_flight = False
        self._suspend_task = None
        if rc == 0 and slept:
            self._suspend_retry_at = 0.0
            self._last_suspend_error = ""
            decky.logger.info("ScreenTime: woke after %.0f s suspend.",
                              t1_wall - t0_wall)
        else:
            self._suspend_retry_at = self._now() + SUSPEND_RETRY_S
            self._last_suspend_error = err or f"suspend rc={rc}, slept={slept}"
            decky.logger.warning("ScreenTime: suspend failed (%s); retry in %.0f s.",
                                 self._last_suspend_error, SUSPEND_RETRY_S)
        self._maybe_persist(self._now(), force=True)

    # ---- loop / lifecycle ----
    async def _tick_once(self) -> None:
        if self.tracker is None:
            return
        now_wall = self._now()
        now_mono = self._mono()
        appid = self.detector.detect()
        self._game_appid = appid
        out = self.tracker.tick(now_wall, now_mono, appid is not None, appid)
        if out.toasts:
            await self._emit_outcome_toasts(out.toasts)
        if out.clear_rtc:
            self._clear_rtc()
        if out.enforce:
            await self._enforce(out.enforce, out.enforce_remaining_s, now_wall)
        else:
            self._arm_kind = None
            self._arm_at = 0.0
        self._maybe_persist(now_wall, force=out.important)

    async def _loop(self) -> None:
        while True:
            try:
                await self._tick_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                decky.logger.exception("ScreenTime: tick failed")
            await asyncio.sleep(TICK_S)

    async def _main(self) -> None:
        self._load_settings()
        now_wall = time.time()
        self.tracker = Tracker(self.settings, now_wall=now_wall)
        self.tracker.restore(read_json(self._state_path()), now_wall)
        self.pin = PinManager(self._pin_path(), now_fn=self._now)
        self._unloaded = False
        if self.tracker.break_until <= now_wall:
            # Drop a stale RTC alarm from an interrupted break (crash/update).
            self._disarm_rtc_file()
        decky.logger.info(
            "ScreenTime v2 loaded (enabled=%s, played=%.0fs, break_until=%s, pin=%s)",
            self.settings.get("enabled"), self.tracker.played_s,
            int(self.tracker.break_until), self.pin.has_pin(),
        )
        self._task = asyncio.create_task(self._loop())

    async def _unload(self) -> None:
        self._unloaded = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._suspend_task is not None:
            self._suspend_task.cancel()
            self._suspend_task = None
        self._persist_state()
        self._clear_rtc()
        decky.logger.info("ScreenTime v2 unloaded.")

    async def _uninstall(self) -> None:
        decky.logger.info("ScreenTime v2 uninstalled.")

    # ---- IPC ----
    async def get_state(self) -> Dict[str, Any]:
        now = self._now()
        tr = self.tracker
        enabled = bool(self.settings.get("enabled", True))
        state = "idle"
        break_remaining = 0.0
        if enabled and tr is not None:
            if tr.is_locked():
                state = "locked"
            elif tr.break_until > now:
                state = "break"
                break_remaining = max(0.0, tr.break_until - now)
            elif self._game_appid is not None:
                state = "playing"
        pin_status = self.pin.status() if self.pin is not None else {
            "pin_set": False, "unlocked": False, "lockout_remaining_s": 0.0}
        session_limit_s = float(self.settings["session_min"]) * 60.0
        session_remaining = 0.0
        if tr is not None:
            session_remaining = max(0.0, session_limit_s - tr.session_s)
        return {
            "enabled": enabled,
            "state": state,
            "game_running": self._game_appid is not None,
            "game_appid": self._game_appid or "",
            "played_today_s": round(tr.played_s, 1) if tr is not None else 0.0,
            "daily_limit_s": float(self.settings["daily_limit_min"]) * 60.0,
            "session_s": round(tr.session_s, 1) if tr is not None else 0.0,
            "session_min": int(self.settings["session_min"]),
            "break_min": int(self.settings["break_min"]),
            "daily_limit_min": int(self.settings["daily_limit_min"]),
            "warn_sec": int(self.settings["warn_sec"]),
            "session_remaining_s": round(session_remaining, 1),
            "break_remaining_s": round(break_remaining, 1),
            "seconds_until_midnight": round(max(0.0, next_midnight(now) - now), 1),
            "today": tr.day if tr is not None else local_day(now),
            "pin_set": pin_status["pin_set"],
            "unlocked": pin_status["unlocked"],
            "lockout_remaining_s": pin_status["lockout_remaining_s"],
            "suspend_in_flight": self._suspend_in_flight,
            "suspend_error": self._last_suspend_error,
            "rtc_wake_supported": os.path.exists(RTC_WAKEALARM),
        }

    async def set_settings(self, patch: Any) -> bool:
        if not isinstance(patch, dict) or self.tracker is None or self.pin is None:
            return False
        if not self.pin.can_change():
            return False
        allowed = {key: value for key, value in patch.items() if key in SETTING_RANGES}
        if not allowed:
            return True
        self.settings = sanitize_settings(allowed, base=self.settings)
        self.tracker.settings = self.settings
        self.pin.touch()
        self._save_settings()
        self._maybe_persist(time.time(), force=True)
        return True

    async def set_enabled(self, enabled: Any) -> bool:
        if self.tracker is None or self.pin is None:
            return False
        if not self.pin.can_change():
            return False
        self.settings["enabled"] = bool(enabled)
        self.tracker.settings = self.settings
        self.pin.touch()
        self._save_settings()
        self._maybe_persist(time.time(), force=True)
        decky.logger.info("ScreenTime: enabled=%s", self.settings["enabled"])
        return True

    async def setup_pin(self, pin: Any) -> bool:
        if self.pin is None:
            return False
        ok = self.pin.setup(pin if isinstance(pin, str) else "")
        if ok:
            decky.logger.info("ScreenTime: PIN configured.")
        return ok

    async def unlock(self, pin: Any) -> bool:
        if self.pin is None:
            return False
        return self.pin.unlock(pin if isinstance(pin, str) else "")

    async def lock(self) -> None:
        if self.pin is not None:
            self.pin.lock()

    async def change_pin(self, new_pin: Any) -> bool:
        if self.pin is None:
            return False
        ok = self.pin.change(new_pin if isinstance(new_pin, str) else "")
        if ok:
            decky.logger.info("ScreenTime: PIN changed.")
        return ok

    async def remove_pin(self) -> bool:
        if self.pin is None:
            return False
        ok = self.pin.remove()
        if ok:
            decky.logger.info("ScreenTime: PIN removed.")
        return ok
