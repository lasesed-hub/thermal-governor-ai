"""Target discovery and process control (pause / throttle / resume).

Safety rules baked in:

* Nothing happens unless the caller explicitly opts in with ``apply=True``
  (the CLI's ``--apply`` flag).  In dry-run mode every action is only logged.
* Critical system processes (init/systemd, kernel threads, the display server,
  the Windows session processes, …) are on a hard-coded protection list and are
  **never** touched, even if the user names them.
* The governor itself, its parent shell and the whole ancestor chain are
  protected: the governor can never pause itself.
* If no target was given, nothing is targeted — temperature watching is read-only.
* Every pause is tracked so :meth:`release_all` can resume the workers on exit,
  SIGINT or SIGTERM.

How the two protection actions work:

* **THROTTLE (감속)** — *duty-cycle pausing*: the targets are stopped for a
  fraction of every polling interval (``--throttle-duty``, default 50 %) and
  resumed for the rest.  Lowering the OS nice value was deliberately avoided
  because an unprivileged user can lower priority but usually cannot raise it
  back, which would make "restore on exit" impossible.
* **PAUSE (일시정지)** — the targets stay stopped (``SIGSTOP`` / Windows
  suspend) until the temperature falls to the resume threshold, then get
  ``SIGCONT`` / resume automatically.

``psutil`` is used when available (cross-platform); on Linux without psutil the
controller falls back to ``/proc`` + ``os.kill``.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import signal
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

log = logging.getLogger("thermal_governor.controller")

__all__ = [
    "PROTECTED_NAMES",
    "PROTECTED_PATTERNS",
    "ProcessInfo",
    "ActionEvent",
    "ProcessController",
    "TargetError",
    "is_protected_name",
    "discover_targets",
    "get_self_and_ancestors",
]

# Names (lower-case, without ".exe") that are never allowed to be targeted.
PROTECTED_NAMES: frozenset = frozenset(
    {
        # POSIX / Linux
        "init", "systemd", "systemd-journald", "systemd-logind", "systemd-udevd",
        "kthreadd", "kworker", "ksoftirqd", "migration", "watchdog", "rcu_sched",
        "rcu_preempt", "rcu_tasks_kthread", "kswapd0", "kcompactd0", "kdevtmpfs",
        "dbus-daemon", "dbus", "udevd", "xorg", "xwayland", "gnome-shell",
        "gnome-session-binary", "plasmashell", "kwin", "kwin_x11", "kwin_wayland",
        "sddm", "gdm", "gdm3", "lightdm", "login", "sshd", "cron", "crond",
        "rsyslogd", "networkmanager", "pipewire", "pipewire-pulse", "pulseaudio",
        "wireplumber", "snapd", "containerd", "dockerd", "unix_chkpwd", "polkitd",
        "accounts-daemon", "upowerd", "thermald", "irqbalance",
        # Windows
        "system", "system idle process", "idle", "registry", "memory compression",
        "smss", "csrss", "wininit", "winlogon", "services", "lsass", "lsaiso",
        "svchost", "dwm", "explorer", "taskhostw", "sihost", "ctfmon",
        "fontdrvhost", "msmpeng", "securityhealthservice", "securityhealthsystray",
        "spoolsv", "searchindexer", "searchhost", "startmenuexperiencehost",
        "shellexperiencehost", "runtimebroker", "audiodg", "conhost",
        "wudfhost", "win32k", "smartscreen", "lockapp",
    }
)


# Glob families for critical processes whose exact instance names vary:
# kernel threads carry "/<cpu>" or "-<flags>" suffixes (kworker/0:1-events,
# ksoftirqd/0, migration/0, rcu_sched, ...) and systemd units are named
# "systemd-<unit>" (systemd-resolved, systemd-timesyncd, systemd-networkd, ...).
# Matched case-insensitively against the normalized process name (no .exe).
PROTECTED_PATTERNS: Tuple[str, ...] = (
    "kworker*",
    "ksoftirqd*",
    "kthreadd*",
    "migration*",
    "watchdog*",
    "rcu_*",
    "rcu*",
    "kswapd*",
    "kcompactd*",
    "khugepaged*",
    "irq/*",
    "cpuhp/*",
    "systemd-*",
    "systemd.*",
    "systemd*",
    "dbus-broker*",
    "dbus-daemon*",
)


class TargetError(ValueError):
    """Raised for invalid target selections."""


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    name: str
    cmdline: str = ""
    username: str = ""

    def as_dict(self) -> dict:
        return {"pid": self.pid, "name": self.name, "cmdline": self.cmdline, "username": self.username}


@dataclass
class ActionEvent:
    timestamp: float
    action: str        # "pause" | "resume" | "throttle" | "throttle-pulse" | "restore" | "skip"
    pid: Optional[int]
    name: str
    applied: bool      # True if a real OS call was made
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "timestamp": round(self.timestamp, 3),
            "action": self.action,
            "pid": self.pid,
            "name": self.name,
            "applied": self.applied,
            "detail": self.detail,
        }


def _norm(name: str) -> str:
    low = name.strip().lower()
    if low.endswith(".exe"):
        low = low[:-4]
    return low


def is_protected_name(name: str, protected_names: Iterable[str] = PROTECTED_NAMES) -> bool:
    """True if ``name`` is a protected system process.

    Matches (a) exact names from ``protected_names`` (case-insensitive, with
    ``.exe`` stripped), (b) glob entries supplied in ``protected_names``, and
    (c) the built-in glob families in :data:`PROTECTED_PATTERNS` such as
    ``kworker*`` (kworker/0:1-events), ``ksoftirqd*`` (ksoftirqd/0) and
    ``systemd-*`` (systemd-resolved).
    """
    norm = _norm(name)
    if not norm:
        return False
    for entry in protected_names:
        pattern = _norm(str(entry))
        if not pattern:
            continue
        if norm == pattern:
            return True
        if any(ch in pattern for ch in "*?[") and fnmatch.fnmatch(norm, pattern):
            return True
    for pattern in PROTECTED_PATTERNS:
        if fnmatch.fnmatch(norm, pattern):
            return True
    return False


# --------------------------------------------------------------------------- #
# Process inspection helpers
# --------------------------------------------------------------------------- #

def _psutil():
    try:
        import psutil  # type: ignore

        return psutil
    except Exception:
        return None


def get_self_and_ancestors(start_pid: Optional[int] = None) -> Set[int]:
    """Return the governor's own PID, its ancestors, and PID 0/1."""
    pid = start_pid if start_pid is not None else os.getpid()
    protected: Set[int] = {0, 1, pid}
    psutil = _psutil()
    if psutil is not None:
        try:
            proc = psutil.Process(pid)
            protected.add(proc.ppid())
            for parent in proc.parents():
                protected.add(parent.pid)
            return protected
        except Exception:
            pass
    # /proc fallback (Linux)
    cur = pid
    for _ in range(64):
        try:
            with open(f"/proc/{cur}/stat", "r", encoding="utf-8", errors="replace") as fh:
                data = fh.read()
            tail = data[data.rfind(")") + 2 :].split()
            ppid = int(tail[1])
        except Exception:
            break
        if ppid <= 1 or ppid in protected:
            break
        protected.add(ppid)
        cur = ppid
    return protected


def _info_from_psutil(proc) -> ProcessInfo:
    try:
        name = proc.name()
    except Exception:
        name = "?"
    try:
        cmdline = " ".join(proc.cmdline())
    except Exception:
        cmdline = ""
    try:
        username = proc.username() or ""
    except Exception:
        username = ""
    return ProcessInfo(pid=proc.pid, name=name, cmdline=cmdline, username=username)


def _list_processes_procfs() -> List[ProcessInfo]:
    out: List[ProcessInfo] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as fh:
                name = fh.read().strip()
        except OSError:
            continue
        cmdline = ""
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmdline = fh.read().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        out.append(ProcessInfo(pid=pid, name=name, cmdline=cmdline))
    return out


def _process_info(pid: int) -> Optional[ProcessInfo]:
    psutil = _psutil()
    if psutil is not None:
        try:
            return _info_from_psutil(psutil.Process(pid))
        except Exception:
            return None
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as fh:
            name = fh.read().strip()
        cmdline = ""
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmdline = fh.read().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        return ProcessInfo(pid=pid, name=name, cmdline=cmdline)
    except OSError:
        return None


def discover_targets(
    pids: Optional[Sequence[int]] = None,
    names: Optional[Sequence[str]] = None,
    protected_names: Iterable[str] = PROTECTED_NAMES,
    protected_pids: Optional[Iterable[int]] = None,
    self_pid: Optional[int] = None,
) -> Tuple[List[ProcessInfo], List[Tuple[int, str, str]]]:
    """Resolve ``--pid`` / ``--name`` selections into safe targets.

    Returns ``(targets, skipped)`` where ``skipped`` holds
    ``(pid, name, reason)`` tuples for anything protected or missing.
    """
    protected_pids_set = set(protected_pids) if protected_pids is not None else get_self_and_ancestors(self_pid)
    protected_pids_set |= {0, 1, os.getpid() if self_pid is None else self_pid}

    found: Dict[int, ProcessInfo] = {}
    skipped: List[Tuple[int, str, str]] = []

    for raw_pid in pids or []:
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            skipped.append((-1, str(raw_pid), "invalid PID"))
            continue
        if pid <= 0:
            skipped.append((pid, "?", "invalid PID"))
            continue
        info = _process_info(pid)
        if info is None:
            skipped.append((pid, "?", "process not found"))
            continue
        found[pid] = info

    patterns = [p.strip() for p in (names or []) if p.strip()]
    if patterns:
        psutil = _psutil()
        if psutil is not None:
            procs = []
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    procs.append(ProcessInfo(pid=proc.info["pid"], name=proc.info["name"] or ""))
                except Exception:
                    continue
        elif os.path.isdir("/proc"):
            procs = _list_processes_procfs()
        else:
            raise TargetError("psutil is not installed and /proc is unavailable; cannot match by name")
        for info in procs:
            low_name = info.name.lower()
            low_noext = _norm(info.name)
            for pat in patterns:
                low_pat = pat.lower()
                if fnmatch.fnmatch(low_name, low_pat) or fnmatch.fnmatch(low_noext, _norm(pat)):
                    found.setdefault(info.pid, info)
                    break

    targets: List[ProcessInfo] = []
    for pid in sorted(found):
        info = found[pid]
        if pid in protected_pids_set:
            skipped.append((pid, info.name, "protected: governor / system ancestor"))
            continue
        if is_protected_name(info.name, protected_names):
            skipped.append((pid, info.name, "protected: critical system process"))
            continue
        targets.append(info)
    return targets, skipped


# --------------------------------------------------------------------------- #
# Controller
# --------------------------------------------------------------------------- #

class ProcessController:
    """Applies pause / throttle / resume to the selected targets.

    With ``apply=False`` (the default) this is a *dry-run simulator*: nothing is
    signalled, but the same transitions are recorded as :class:`ActionEvent`\\ s.
    """

    def __init__(
        self,
        targets: Sequence[ProcessInfo],
        apply: bool = False,
        protected_names: Iterable[str] = PROTECTED_NAMES,
        protected_pids: Optional[Iterable[int]] = None,
        clock=None,
    ) -> None:
        self._clock = clock or time.time
        self.apply = bool(apply)
        self.mode = "apply" if self.apply else "dry-run"
        self.events: List[ActionEvent] = []
        self.targets: List[ProcessInfo] = []
        self.skipped: List[Tuple[int, str, str]] = []

        guard = set(protected_pids) if protected_pids is not None else get_self_and_ancestors()
        guard |= {0, 1, os.getpid()}
        for t in targets:
            if t.pid in guard:
                self.skipped.append((t.pid, t.name, "protected: governor / system ancestor"))
            elif is_protected_name(t.name, protected_names):
                self.skipped.append((t.pid, t.name, "protected: critical system process"))
            else:
                self.targets.append(t)

        self._paused: Set[int] = set()
        self._state: Dict[int, str] = {t.pid: "running" for t in self.targets}
        self._names: Dict[int, str] = {t.pid: t.name for t in self.targets}
        self._pulse_active = False

    # -- helpers ----------------------------------------------------------- #
    def _record(self, action: str, pid: Optional[int], name: str, applied: bool, detail: str = "") -> None:
        self.events.append(ActionEvent(self._clock(), action, pid, name, applied, detail))

    def _resolve(self, pid: int) -> str:
        if pid in self._names:
            return self._names[pid]
        info = _process_info(pid)
        name = info.name if info else "?"
        self._names[pid] = name
        return name

    @property
    def paused_pids(self) -> Set[int]:
        return {pid for pid, st in self._state.items() if st == "paused"}

    @property
    def throttled_pids(self) -> Set[int]:
        return {pid for pid, st in self._state.items() if st == "throttled"}

    def state_of(self, pid: int) -> str:
        return self._state.get(pid, "running")

    # -- low-level OS calls ------------------------------------------------ #
    def _os_stop(self, pid: int) -> None:
        if os.name == "nt":
            psutil = _psutil()
            if psutil is None:
                raise RuntimeError("psutil is required to pause processes on Windows")
            psutil.Process(pid).suspend()
        else:
            os.kill(pid, signal.SIGSTOP)

    def _os_cont(self, pid: int) -> None:
        if os.name == "nt":
            psutil = _psutil()
            if psutil is None:
                raise RuntimeError("psutil is required to resume processes on Windows")
            psutil.Process(pid).resume()
        else:
            os.kill(pid, signal.SIGCONT)

    @staticmethod
    def _stop_word() -> str:
        return "suspend" if os.name == "nt" else "SIGSTOP"

    @staticmethod
    def _cont_word() -> str:
        return "resume" if os.name == "nt" else "SIGCONT"

    # -- public actions ---------------------------------------------------- #
    def pause(self, pid: int) -> bool:
        name = self._resolve(pid)
        if self._state.get(pid) == "paused":
            return False
        if not self.apply:
            self._state[pid] = "paused"
            self._record("pause", pid, name, False, f"dry-run: would send {self._stop_word()}")
            return True
        try:
            self._os_stop(pid)
        except Exception as exc:
            self._record("skip", pid, name, False, f"pause failed: {exc}")
            log.warning("cannot pause pid %s (%s): %s", pid, name, exc)
            return False
        self._paused.add(pid)
        self._state[pid] = "paused"
        self._record("pause", pid, name, True, self._stop_word())
        return True

    def resume(self, pid: int) -> bool:
        name = self._resolve(pid)
        if self._state.get(pid) != "paused":
            return False
        if not self.apply:
            self._state[pid] = "running"
            self._record("resume", pid, name, False, f"dry-run: would send {self._cont_word()}")
            return True
        if pid not in self._paused:
            self._state[pid] = "running"
            return False
        try:
            self._os_cont(pid)
        except Exception as exc:
            self._record("skip", pid, name, False, f"resume failed: {exc}")
            # A worker that already exited is normal — not a warning.
            log.info("cannot resume pid %s (%s): %s", pid, name, exc)
            self._paused.discard(pid)
            self._state[pid] = "running"
            return False
        self._paused.discard(pid)
        self._state[pid] = "running"
        self._record("resume", pid, name, True, self._cont_word())
        return True

    def throttle(self, pid: int) -> bool:
        """Mark a target as duty-cycle throttled (arming; actual pulsing in pulse_throttle)."""
        name = self._resolve(pid)
        if self._state.get(pid) == "throttled":
            return False
        if not self.apply:
            self._state[pid] = "throttled"
            self._record("throttle", pid, name, False,
                         "dry-run: would duty-cycle stop/resume (fraction of each interval)")
            return True
        self._state[pid] = "throttled"
        self._record("throttle", pid, name, True, "duty-cycle throttling armed")
        return True

    def restore(self, pid: int) -> bool:
        """Return one PID to running (resume if paused, disarm throttle)."""
        name = self._resolve(pid)
        cur = self._state.get(pid, "running")
        if cur == "running":
            return False
        if cur == "paused":
            did = self.resume(pid)
            self._record("restore", pid, name, self.apply, "priority/state restored")
            return did
        # throttled
        self._state[pid] = "running"
        self._record("restore", pid, name, self.apply, "throttling stopped")
        return True

    def pulse_throttle(self, off_seconds: float) -> List[ActionEvent]:
        """Stop throttled targets for ``off_seconds``, then resume them.

        Called once per polling interval while the level is THROTTLE, so the
        targets run for the remaining part of the interval (duty cycle).
        Never leaves a process stopped: the resume runs in ``finally``.
        """
        start = len(self.events)
        throttled = [t for t in self.targets if self._state.get(t.pid) == "throttled"]
        if not throttled or off_seconds <= 0:
            return []
        if self._paused or self._pulse_active:
            return []

        if not self.apply:
            self._record(
                "throttle-pulse", None, f"{len(throttled)} target(s)", False,
                f"dry-run: would stop for ~{off_seconds:g}s of each interval, then resume",
            )
            return self.events[start:]

        stopped: List[int] = []
        self._pulse_active = True
        try:
            for t in throttled:
                try:
                    self._os_stop(t.pid)
                    stopped.append(t.pid)
                except Exception as exc:
                    self._record("skip", t.pid, t.name, False, f"throttle pulse stop failed: {exc}")
                    log.warning("cannot stop pid %s for throttle pulse: %s", t.pid, exc)
            if stopped:
                self._record("throttle-pulse", None, f"{len(stopped)} target(s)", True,
                             f"stopped for {off_seconds:g}s, then resumed")
                time.sleep(off_seconds)
        finally:
            for pid in stopped:
                try:
                    self._os_cont(pid)
                except Exception as exc:
                    log.warning("cannot resume pid %s after throttle pulse: %s", pid, exc)
            self._pulse_active = False
        return self.events[start:]

    def reconcile(self, desired_mode: str) -> List[ActionEvent]:
        """Bring targets to ``desired_mode`` ('running' | 'throttled' | 'paused').

        Returns the events produced by this call.
        """
        start = len(self.events)
        if desired_mode not in ("running", "throttled", "paused"):
            raise ValueError(f"unknown mode: {desired_mode!r}")
        for t in self.targets:
            pid = t.pid
            cur = self._state.get(pid, "running")
            if desired_mode == cur:
                continue
            if desired_mode == "paused":
                self.pause(pid)
            elif desired_mode == "throttled":
                if cur == "paused":
                    self.resume(pid)
                self.throttle(pid)
            else:  # running
                if cur == "paused":
                    self.resume(pid)
                self.restore(pid)
        return self.events[start:]

    def release_all(self) -> None:
        """Resume every process this controller stopped (idempotent, safe on exit)."""
        for t in self.targets:
            pid = t.pid
            if pid in self._paused or self._state.get(pid) in ("paused", "throttled"):
                try:
                    self.restore(pid)
                except Exception as exc:  # pragma: no cover - best effort
                    log.warning("release_all: pid %s failed: %s", pid, exc)
