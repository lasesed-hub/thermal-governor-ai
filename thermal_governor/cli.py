"""Command-line interface for thermal-governor-ai.

Sub-commands::

    thermal_governor.py status          # one-shot temperature & level report
    thermal_governor.py watch           # monitor loop (dry-run unless --apply)
    thermal_governor.py simulate        # scripted temperature profile, no hardware needed
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import time
from typing import Dict, List, Optional, Sequence, Tuple

from . import __version__
from .controller import (
    PROTECTED_NAMES,
    PROTECTED_PATTERNS,
    ProcessController,
    ProcessInfo,
    discover_targets,
    get_self_and_ancestors,
)
from .governor import Decision, Governor, KindPolicy, Level, Policy, mode_for_level
from .sensors import (
    Sensor,
    SensorError,
    MockSensor,
    detect_sensors,
)

log = logging.getLogger("thermal_governor")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2

LEVEL_ICON = {
    Level.NORMAL: "🟢",
    Level.WARN: "🟡",
    Level.THROTTLE: "🟠",
    Level.PAUSE: "🔴",
}

MODE_TEXT = {
    "running": "running",
    "throttled": "throttled (lower priority)",
    "paused": "paused (SIGSTOP/suspend)",
}


# --------------------------------------------------------------------------- #
# Argument parsing
# --------------------------------------------------------------------------- #

def add_policy_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("temperature thresholds (°C)")
    g.add_argument("--cpu-warn", type=float, default=75.0, help="CPU warning threshold (default 75)")
    g.add_argument("--cpu-throttle", type=float, default=80.0, help="CPU throttle threshold (default 80)")
    g.add_argument("--cpu-pause", type=float, default=85.0, help="CPU pause threshold (default 85)")
    g.add_argument("--cpu-resume", type=float, default=72.0, help="CPU resume threshold (default 72)")
    g.add_argument("--gpu-warn", type=float, default=72.0, help="GPU warning threshold (default 72)")
    g.add_argument("--gpu-throttle", type=float, default=77.0, help="GPU throttle threshold (default 77)")
    g.add_argument("--gpu-pause", type=float, default=82.0, help="GPU pause threshold (default 82)")
    g.add_argument("--gpu-resume", type=float, default=70.0, help="GPU resume threshold (default 70)")
    g.add_argument("--hysteresis", type=float, default=2.0,
                   help="extra °C below warn/throttle needed to step down (default 2.0)")


def add_target_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("targets (workers allowed to be throttled / paused)")
    g.add_argument("--pid", action="append", default=[], metavar="PID",
                   help="target PID (repeatable or comma separated)")
    g.add_argument("--name", action="append", default=[], metavar="PATTERN",
                   help="target process-name glob, e.g. 'python*' or 'blender' (repeatable or comma separated)")
    g.add_argument("--apply", action="store_true",
                   help="actually lower priority / send SIGSTOP|SIGCONT (default is DRY-RUN, no signals)")
    g.add_argument("--show-protected", action="store_true",
                   help="print the built-in protected process list and exit")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="thermal-governor-ai",
        description="CPU/GPU thermal guardian: watch temperatures, throttle or pause the targeted "
                    "AI / render worker processes, resume automatically after cooling down. "
                    "Dry-run by default — signals are sent only with --apply.",
        epilog="Examples:\n"
               "  thermal_governor.py status\n"
               "  thermal_governor.py watch --pid 1234 --dry-run(default)\n"
               "  thermal_governor.py watch --name 'python*' --apply\n"
               "  thermal_governor.py simulate --profile cpu-ramp\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"thermal-governor-ai {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="verbose logging to stderr")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    # status
    sp = sub.add_parser("status", help="read sensors once and print the current protection level")
    add_policy_args(sp)
    add_target_args(sp)
    sp.add_argument("--sensor", action="append", default=[], metavar="BACKEND",
                    help="restrict sensors: nvidia-smi, sysfs, lm-sensors, psutil, lhm")
    sp.add_argument("--lhm-url", default="http://127.0.0.1:8085/data.json",
                    help="LibreHardwareMonitor JSON URL (Windows or any OS serving it)")
    sp.add_argument("--lhm-path", default=None, metavar="FILE",
                    help="local LibreHardwareMonitor data.json file (works on Linux too)")
    sp.add_argument("--mock", metavar="SPEC", help="scripted readings, e.g. 'cpu=91' or 'cpu=60,90;gpu=80'")
    sp.add_argument("--json", action="store_true", help="machine readable JSON output")

    # watch
    wp = sub.add_parser("watch", help="poll sensors in a loop and reconcile targets (dry-run unless --apply)")
    add_policy_args(wp)
    add_target_args(wp)
    wp.add_argument("--interval", type=float, default=2.0, help="polling interval in seconds (default 2.0)")
    wp.add_argument("--throttle-duty", type=float, default=0.5, metavar="FRACTION",
                    help="during THROTTLE, fraction of each interval targets are stopped (0-1, default 0.5)")
    wp.add_argument("--sensor", action="append", default=[], metavar="BACKEND",
                    help="restrict sensors: nvidia-smi, sysfs, lm-sensors, psutil, lhm")
    wp.add_argument("--lhm-url", default="http://127.0.0.1:8085/data.json",
                    help="LibreHardwareMonitor JSON URL (Windows or any OS serving it)")
    wp.add_argument("--lhm-path", default=None, metavar="FILE",
                    help="local LibreHardwareMonitor data.json file (works on Linux too)")
    wp.add_argument("--mock", metavar="SPEC", help="scripted readings, e.g. 'cpu=60,90,70' (for demos/tests)")
    wp.add_argument("--max-ticks", type=int, default=0, help="stop after N ticks (0 = unlimited)")
    wp.add_argument("--duration", type=float, default=0.0, help="stop after N seconds (0 = unlimited)")
    wp.add_argument("--json", action="store_true", help="emit one JSON object per tick")
    wp.add_argument("--log", metavar="FILE", help="append human-readable log lines to FILE")

    # simulate
    sim = sub.add_parser("simulate", help="run a scripted temperature profile through the governor (no hardware)")
    add_policy_args(sim)
    sim.add_argument("--profile", choices=("cpu-ramp", "gpu-ramp", "flap", "gpu-flap"), default="cpu-ramp",
                     help="built-in profile (default cpu-ramp)")
    sim.add_argument("--temps", metavar="T1,T2,...", help="explicit temperatures in °C (overrides --profile)")
    sim.add_argument("--kind", choices=("cpu", "gpu"), default="cpu", help="kind used with --temps (default cpu)")
    sim.add_argument("--dt", type=float, default=1.0, help="simulated seconds between samples (default 1.0)")
    sim.add_argument("--apply", action="store_true",
                     help="mark the simulated actions as 'would apply' instead of dry-run labels")
    sim.add_argument("--json", action="store_true", help="JSON output")
    return parser


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _split_multi(values: Sequence[str]) -> List[str]:
    out: List[str] = []
    for v in values or []:
        for part in str(v).split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out


def _parse_mock(spec: str) -> List[Sensor]:
    """Parse 'cpu=60,70,90;gpu=50,80' into MockSensor instances."""
    sensors: List[Sensor] = []
    for chunk in spec.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            raise ValueError(f"invalid --mock spec {chunk!r} (expected kind=t1,t2,...)")
        kind, values = chunk.split("=", 1)
        kind = kind.strip().lower()
        if kind not in ("cpu", "gpu"):
            raise ValueError(f"invalid --mock kind {kind!r} (allowed: cpu, gpu)")
        try:
            temps = [float(x) for x in values.split(",") if x.strip() != ""]
        except ValueError as exc:
            raise ValueError(f"invalid temperature in --mock {values!r}") from exc
        if not temps:
            raise ValueError("--mock needs at least one temperature")
        sensors.append(MockSensor(name=f"mock-{kind}", temps=temps, kind=kind, sensor_name=f"Mock {kind.upper()}"))
    if not sensors:
        raise ValueError("empty --mock spec")
    return sensors


def make_policy(args: argparse.Namespace) -> Policy:
    policy = Policy(
        cpu=KindPolicy(args.cpu_warn, args.cpu_throttle, args.cpu_pause, args.cpu_resume),
        gpu=KindPolicy(args.gpu_warn, args.gpu_throttle, args.gpu_pause, args.gpu_resume),
        hysteresis_c=args.hysteresis,
    )
    policy.validate()
    return policy


def build_sensors(args: argparse.Namespace) -> List[Sensor]:
    if getattr(args, "mock", None):
        return _parse_mock(args.mock)
    return detect_sensors(
        prefer=_split_multi(getattr(args, "sensor", [])),
        lhm_url=args.lhm_url,
        lhm_path=getattr(args, "lhm_path", None),
    )


def read_all(sensors: Sequence[Sensor]) -> Tuple[list, List[str]]:
    readings = []
    errors: List[str] = []
    for s in sensors:
        try:
            readings.extend(s.read())
        except SensorError as exc:
            errors.append(f"{s.name}: {exc}")
        except Exception as exc:  # defensive: a sensor bug must not crash the guardian
            errors.append(f"{s.name}: unexpected error: {exc}")
    return readings, errors


def policy_violations(level: Level, kind: str, policy: Policy, temp: Optional[float]) -> str:
    pol = policy.for_kind(kind)
    if pol is None or temp is None:
        return ""
    return f"{kind} {temp:.1f}°C (warn {pol.warn_c:g} / throttle {pol.throttle_c:g} / pause {pol.pause_c:g} / resume {pol.resume_c:g})"


def _targets_from_args(args: argparse.Namespace, commander) -> Tuple[List[ProcessInfo], List[Tuple[int, str, str]]]:
    pids = _split_multi(args.pid)
    names = _split_multi(args.name)
    pid_ints: List[int] = []
    skipped: List[Tuple[int, str, str]] = []
    for p in pids:
        try:
            pid_ints.append(int(p))
        except ValueError:
            skipped.append((-1, p, "invalid PID"))
    if not pid_ints and not names:
        return [], skipped
    found, more = discover_targets(pids=pid_ints, names=names)
    return found, skipped + more


def format_targets(targets: Sequence[ProcessInfo], skipped: Sequence[Tuple[int, str, str]]) -> str:
    if not targets and not skipped:
        return "  (none — no --pid/--name given; temperature watching only, nothing will be signalled)"
    lines = []
    for t in targets:
        lines.append(f"  ✓ pid {t.pid:<7} {t.name}")
    for pid, name, reason in skipped:
        lines.append(f"  ✗ pid {pid:<7} {name} — SKIPPED: {reason}")
    return "\n".join(lines)


def _setup_logging(verbose: bool, log_file: Optional[str] = None) -> None:
    root = logging.getLogger("thermal_governor")
    root.handlers.clear()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    if verbose:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        root.addHandler(h)
    if log_file:
        h = logging.FileHandler(log_file, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        root.addHandler(h)


def _describe_planned_action(level: Level, target_count: int, apply: bool) -> str:
    verb = "apply" if apply else "would"
    if level == Level.PAUSE:
        return f"{verb}: pause {target_count} target(s) (SIGSTOP/suspend)"
    if level == Level.THROTTLE:
        return f"{verb}: throttle {target_count} target(s) (duty-cycle stop/resume)"
    if level == Level.WARN:
        return "warn only — processes untouched"
    return f"{verb}: resume targets and return them to normal running state"


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_status(args: argparse.Namespace) -> int:
    policy = make_policy(args)
    sensors = build_sensors(args)
    readings, errors = read_all(sensors)
    gov = Governor(policy)
    decision = gov.update(readings)
    targets, skipped = _targets_from_args(args, "status")

    if args.json:
        payload = {
            "version": __version__,
            "mode": "dry-run",
            "policy": policy.as_dict(),
            "sensors": [s.name for s in sensors],
            "decision": decision.as_dict(),
            "sensor_errors": errors,
            "targets": [t.as_dict() for t in targets],
            "skipped": [{"pid": p, "name": n, "reason": r} for p, n, r in skipped],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK if readings else EXIT_ERROR

    print(f"thermal-governor-ai {__version__} — status (read-only, dry-run)")
    if not sensors:
        print("No supported temperature sensor was detected on this machine.")
        print("  • NVIDIA GPU : install the NVIDIA driver (nvidia-smi on PATH)")
        print("  • Linux CPU  : check /sys/class/hwmon or install lm-sensors")
        print("  • Windows    : run LibreHardwareMonitor with its web server on http://127.0.0.1:8085")
        return EXIT_ERROR

    print(f"\nSensors ({len(sensors)} backend(s)):")
    if not readings:
        print("  (no valid reading)")
    for r in readings:
        kind_level = decision.kind_levels.get(r.kind, Level.NORMAL)
        note = policy_violations(kind_level, r.kind, policy, r.temp_c)
        print(f"  {LEVEL_ICON[kind_level]} [{r.kind.upper():3}] {r.sensor:<38} {r.temp_c:6.1f}°C   {note}")
    for err in errors:
        print(f"  ⚠ {err}")

    print(f"\nOverall level : {LEVEL_ICON[decision.level]} {decision.level.label}")
    if decision.max_temp_c is not None:
        print(f"Hottest       : {decision.max_temp_c:.1f}°C")
    for reason in decision.reasons:
        print(f"  · {reason}")
    print("\nTargets:")
    print(format_targets(targets, skipped))
    print("\nNote: status never signals anything. Use `watch --apply` to enable real actions.")
    return EXIT_OK if readings else EXIT_ERROR


def cmd_watch(args: argparse.Namespace) -> int:
    policy = make_policy(args)
    sensors = build_sensors(args)
    if not sensors:
        print("No supported temperature sensor detected — nothing to watch.", file=sys.stderr)
        print("(Tip: try `simulate` to see the controller in action without hardware.)", file=sys.stderr)
        return EXIT_ERROR

    targets, skipped = _targets_from_args(args, "watch")
    controller = ProcessController(targets, apply=args.apply)
    governor = Governor(policy)

    if not args.json:
        mode_banner = "APPLY (real signals enabled)" if args.apply else "DRY-RUN (no signals will be sent)"
        print(f"thermal-governor-ai {__version__} — watch — {mode_banner}")
        print(f"Polling every {args.interval:g}s · sensors: {', '.join(s.name for s in sensors)}")
        print("Targets:")
        print(format_targets(controller.targets, skipped + controller.skipped))
        print("-" * 72)
        sys.stdout.flush()

    stopping = {"flag": False}

    def _handle(signum, _frame):
        stopping["flag"] = True

    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGINT, _handle)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle)
    except ValueError:  # not in the main thread (e.g. unit tests)
        old_int = old_term = None

    start = time.monotonic()
    tick = 0
    had_reading = False
    exit_code = EXIT_OK
    try:
        while not stopping["flag"]:
            tick_start = time.monotonic()
            tick += 1
            readings, errors = read_all(sensors)
            if readings:
                had_reading = True
            decision = governor.update(readings)
            events = list(controller.reconcile(decision.mode))
            if decision.mode == "throttled" and controller.targets and not controller.paused_pids:
                events += controller.pulse_throttle(args.interval * args.throttle_duty)

            if args.json:
                payload = {"tick": tick, "mode": controller.mode, "decision": decision.as_dict(),
                           "events": [e.as_dict() for e in events], "sensor_errors": errors}
                print(json.dumps(payload, ensure_ascii=False))
            else:
                ts = time.strftime("%H:%M:%S")
                temps = " ".join(f"{k.upper()} {v:.1f}°C" for k, v in decision.kind_temps.items()) or "no data"
                line = f"[{ts}] {LEVEL_ICON[decision.level]} {decision.level.label:<8} {temps}"
                if decision.changed:
                    line += f"  ← from {decision.previous.label}"
                print(line)
                for reason in decision.reasons:
                    if decision.changed or args.verbose:
                        print(f"           · {reason}")
                for err in errors:
                    print(f"           ⚠ {err}")
                if decision.changed:
                    old_mode = mode_for_level(decision.previous)
                    new_mode = decision.mode
                    if new_mode != old_mode:
                        print(f"           → {_describe_planned_action(decision.level, len(controller.targets), args.apply)}")
                    log.info("level %s -> %s (mode %s -> %s)", decision.previous.label, decision.level.label, old_mode, new_mode)
                for ev in events:
                    tag = "APPLIED" if ev.applied else "planned"
                    print(f"           · {tag}: {ev.action} pid {ev.pid} ({ev.name}) {ev.detail}")
                    log.info("%s %s pid=%s name=%s detail=%s", tag, ev.action, ev.pid, ev.name, ev.detail)
            sys.stdout.flush()

            if args.max_ticks and tick >= args.max_ticks:
                break
            if args.duration and (time.monotonic() - start) >= args.duration:
                break
            # interruptible sleep in small slices; the throttle pulse above counts toward the interval
            wait_until = tick_start + max(0.0, args.interval)
            while not stopping["flag"] and time.monotonic() < wait_until:
                time.sleep(min(0.1, max(0.0, wait_until - time.monotonic())))
    except Exception as exc:  # pragma: no cover
        log.exception("watch loop crashed")
        print(f"watch loop crashed: {exc}", file=sys.stderr)
        exit_code = EXIT_ERROR
    finally:
        # ALWAYS give the paused workers their CPU back.
        controller.release_all()
        try:
            if old_int is not None:
                signal.signal(signal.SIGINT, old_int)
            if old_term is not None:
                signal.signal(signal.SIGTERM, old_term)
        except ValueError:
            pass
        if tick > 0 and not had_reading:
            # Every tick failed to produce a single reading: this is a sensor error,
            # not a normal exit (README: exit code 1 = 센서 없음/오류).
            exit_code = EXIT_ERROR
            print(
                "!! No sensor produced a valid reading during this watch session — exiting with code 1.",
                file=sys.stderr,
            )
        if not args.json:
            if controller.apply and (controller.paused_pids or controller.throttled_pids):
                print("!! Some targets are still paused/throttled — release may have failed.", file=sys.stderr)
                exit_code = EXIT_ERROR
            elif args.apply and controller.targets:
                print("-" * 72)
                print("Shutting down: all targeted processes resumed and priorities restored.")
            else:
                print("-" * 72)
                print("Stopped (dry-run — nothing was signalled).")
    return exit_code


def _profile_temps(args: argparse.Namespace) -> Tuple[str, List[float]]:
    if args.temps:
        try:
            temps = [float(x) for x in args.temps.replace(" ", "").split(",") if x != ""]
        except ValueError as exc:
            raise ValueError(f"invalid --temps value: {args.temps!r}") from exc
        if not temps:
            raise ValueError("--temps needs at least one temperature")
        return args.kind, temps
    if args.profile == "cpu-ramp":
        return "cpu", [50, 60, 70, 76, 81, 85, 88, 90, 88, 84, 80, 76, 73, 72, 68, 60]
    if args.profile == "gpu-ramp":
        return "gpu", [50, 60, 69, 73, 78, 82, 85, 84, 80, 76, 72, 70, 66, 60]
    if args.profile == "flap":
        return "cpu", [70, 74, 76, 77, 76, 75, 74, 80, 81, 79, 78, 77, 74, 72, 70]
    if args.profile == "gpu-flap":
        return "gpu", [66, 70, 72, 73, 72, 71, 70, 76, 78, 76, 74, 72, 70, 68]
    raise ValueError(f"unknown profile: {args.profile}")


def cmd_simulate(args: argparse.Namespace) -> int:
    policy = make_policy(args)
    kind, temps = _profile_temps(args)

    now = {"t": 0.0}

    def clock() -> float:
        return now["t"]

    governor = Governor(policy, clock=clock)
    sensor = MockSensor(name=f"sim-{kind}", temps=temps, kind=kind, sensor_name=f"Simulated {kind.upper()}")

    timeline = []
    for temp in temps:
        now["t"] += args.dt
        decision = governor.update(sensor.read())
        timeline.append(decision)

    if args.json:
        print(json.dumps([d.as_dict() for d in timeline], ensure_ascii=False, indent=2))
        return EXIT_OK

    mode_banner = "dry-run labels" if not args.apply else "--apply (simulated)"
    print(f"thermal-governor-ai {__version__} — simulate — kind={kind} — {mode_banner}")
    print(f"profile: {'custom' if args.temps else args.profile} · {len(temps)} samples · dt={args.dt:g}s")
    print(f"policy: warn {policy.for_kind(kind).warn_c:g} / throttle {policy.for_kind(kind).throttle_c:g} / "
          f"pause {policy.for_kind(kind).pause_c:g} / resume {policy.for_kind(kind).resume_c:g} °C, "
          f"hysteresis {policy.hysteresis_c:g} °C")
    print("-" * 74)
    print(f"{'#':>2}  {'t(s)':>6}  {'temp':>7}  {'level':<8}  action")
    counts = {lvl: 0 for lvl in Level}
    transitions = 0
    for idx, d in enumerate(timeline, 1):
        counts[d.level] += 1
        if d.changed:
            transitions += 1
            action = _describe_planned_action(d.level, 1, args.apply).replace(" 1 target(s)", " target")
            if d.previous == Level.PAUSE and d.level == Level.NORMAL:
                action = ("resume" if args.apply else "would resume") + " target (SIGCONT) + restore normal state"
            mark = f"  ← {d.previous.label}"
        else:
            action = ""
            mark = ""
        icon = LEVEL_ICON[d.level]
        print(f"{idx:>2}  {d.timestamp:>6.1f}  {d.max_temp_c:>6.1f}°  {icon} {d.level.label:<6}{mark:<14} {action}")
    print("-" * 74)
    print("summary: " + " · ".join(f"{lvl.label} {counts[lvl]}" for lvl in Level) + f" · transitions {transitions}")
    print("Reminder: simulate never touches processes. Use `watch --apply` for real actions.")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_USAGE

    if getattr(args, "show_protected", False):
        print("# exact names")
        print("\n".join(sorted(PROTECTED_NAMES)))
        print("# glob patterns")
        print("\n".join(PROTECTED_PATTERNS))
        return EXIT_OK

    _setup_logging(getattr(args, "verbose", False), getattr(args, "log", None))

    try:
        if args.command == "status":
            return cmd_status(args)
        if args.command == "watch":
            if args.interval < 0:
                print("--interval must be >= 0", file=sys.stderr)
                return EXIT_USAGE
            if not (0.0 <= args.throttle_duty <= 1.0):
                print("--throttle-duty must be between 0 and 1", file=sys.stderr)
                return EXIT_USAGE
            return cmd_watch(args)
        if args.command == "simulate":
            return cmd_simulate(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        return EXIT_OK
    parser.print_help()
    return EXIT_USAGE


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
