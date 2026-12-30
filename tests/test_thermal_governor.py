"""Unit tests for thermal-governor-ai (python3 -m unittest discover -s tests -v).

Only the standard library is required.  Tests that actually send SIGSTOP/SIGCONT
are skipped automatically on Windows (the code path there uses psutil, which is
not guaranteed to be installed in CI).
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from thermal_governor import __version__
from thermal_governor.cli import build_parser, main
from thermal_governor.controller import (
    PROTECTED_NAMES,
    ProcessController,
    ProcessInfo,
    discover_targets,
    get_self_and_ancestors,
    is_protected_name,
)
from thermal_governor.governor import (
    Decision,
    Governor,
    KindPolicy,
    Level,
    Policy,
    level_name,
    mode_for_level,
)
from thermal_governor.sensors import (
    LibreHardwareMonitorSensor,
    MockSensor,
    NvidiaSmiSensor,
    Reading,
    Sensor,
    SensorError,
    detect_sensors,
    parse_lhm_json,
    parse_lm_sensors_json,
    parse_nvidia_smi,
    parse_sysfs,
)


def run_cli(argv):
    """Run cli.main with captured stdout/stderr, returning (code, out, err)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------- #
# Sensors
# --------------------------------------------------------------------------- #

class NvidiaSmiParseTest(unittest.TestCase):
    def test_parses_multiple_gpus(self):
        text = (
            "0, NVIDIA GeForce RTX 4090, 63\n"
            "1, NVIDIA GeForce RTX 3060, 45\n"
        )
        readings = parse_nvidia_smi(text)
        self.assertEqual(len(readings), 2)
        self.assertEqual(readings[0].kind, "gpu")
        self.assertEqual(readings[0].temp_c, 63.0)
        self.assertIn("RTX 4090", readings[0].sensor)
        self.assertEqual(readings[1].temp_c, 45.0)

    def test_skips_na_and_blank_lines(self):
        text = "\n0, GPU, [N/A]\n1, GPU, 55\n"
        readings = parse_nvidia_smi(text)
        self.assertEqual([r.temp_c for r in readings], [55.0])

    def test_skips_implausible_values(self):
        readings = parse_nvidia_smi("0, GPU, 999\n1, GPU, 50\n")
        self.assertEqual([r.temp_c for r in readings], [50.0])

    def test_handles_comma_in_name(self):
        readings = parse_nvidia_smi("0, NVIDIA A100, PCIe, 71\n")
        self.assertEqual(len(readings), 1)
        self.assertEqual(readings[0].temp_c, 71.0)

    def test_missing_binary_raises_sensor_error(self):
        sensor = NvidiaSmiSensor(binary="/nonexistent/nvidia-smi")
        self.assertFalse(sensor.available())
        with self.assertRaises(SensorError):
            sensor.read()

    @unittest.skipIf(os.name == "nt", "shell script stub is POSIX only")
    def test_fake_binary_is_executed(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "nvidia-smi")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho '0, Fake GPU, 66'\n")
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
            sensor = NvidiaSmiSensor(binary=path)
            self.assertTrue(sensor.available())
            readings = sensor.read()
            self.assertEqual(readings[0].temp_c, 66.0)
            self.assertEqual(readings[0].source, "nvidia-smi")


class MockSensorTest(unittest.TestCase):
    def test_sequence_repeats_last_value(self):
        s = MockSensor("mock", [50, 60, 70], kind="cpu")
        self.assertEqual([s.read()[0].temp_c for _ in range(4)], [50.0, 60.0, 70.0, 70.0])
        self.assertEqual(s.read_count, 4)

    def test_callable_and_none_failure(self):
        values = iter([55.0, None])
        s = MockSensor("mock", lambda: next(values), kind="gpu")
        self.assertEqual(s.read()[0].temp_c, 55.0)
        with self.assertRaises(SensorError):
            s.read()

    def test_invalid_kind_rejected(self):
        with self.assertRaises(ValueError):
            MockSensor("mock", [50], kind="disk")

    def test_empty_sequence_rejected(self):
        with self.assertRaises(ValueError):
            MockSensor("mock", [])


class LmSensorsParseTest(unittest.TestCase):
    SAMPLE = {
        "coretemp-isa-0000": {
            "Adapter": "ISA adapter",
            "Package id 0": {"temp1_input": 54.0, "temp1_max": 100.0},
            "Core 0": {"temp2_input": 52.0},
        },
        "nouveau-pci-0100": {
            "temp1": {"temp1_input": 61.0},
        },
        "nvme-pci-0200": {
            "Composite": {"temp1_input": 39.8},
        },
    }

    def test_classifies_cpu_and_gpu(self):
        readings = parse_lm_sensors_json(self.SAMPLE)
        kinds = {r.kind for r in readings}
        self.assertEqual(kinds, {"cpu", "gpu"})
        gpu = [r for r in readings if r.kind == "gpu"]
        self.assertEqual(gpu[0].temp_c, 61.0)
        cpu_temps = sorted(r.temp_c for r in readings if r.kind == "cpu")
        self.assertEqual(cpu_temps, [52.0, 54.0])

    def test_ignores_non_temp_and_non_numeric(self):
        data = {
            "coretemp-isa-0000": {
                "Package id 0": {"temp1_input": "n/a"},
                "fan1": {"fan1_input": 1200.0},
                "Core 0": {"temp2_input": 51.0},
            }
        }
        readings = parse_lm_sensors_json(data)
        self.assertEqual(len(readings), 1)
        self.assertEqual(readings[0].temp_c, 51.0)

    def test_handles_non_dict(self):
        self.assertEqual(parse_lm_sensors_json([]), [])  # type: ignore[arg-type]


class LibreHardwareMonitorParseTest(unittest.TestCase):
    TREE = {
        "Text": "Sensor",
        "Children": [
            {
                "Text": "MSI B550",
                "Children": [
                    {
                        "Text": "AMD Ryzen 7 5800X",
                        "Children": [
                            {"Text": "CPU Package", "SensorType": "Temperature", "Value": "68.5 °C", "Children": []},
                            {"Text": "Core (Tctl/Tdie)", "SensorType": "Temperature", "Value": "70.0 °C", "Children": []},
                            {"Text": "CPU Fan", "SensorType": "Fan", "Value": "1100 RPM", "Children": []},
                        ],
                    },
                    {
                        "Text": "NVIDIA GeForce RTX 4070",
                        "Children": [
                            {"Text": "GPU Core", "SensorType": "Temperature", "Value": "64.0 °C", "Children": []},
                            {"Text": "GPU Fan", "SensorType": "Fan", "Value": "900 RPM", "Children": []},
                        ],
                    },
                ],
            }
        ],
    }

    def test_walks_tree_and_extracts_temps(self):
        readings = parse_lhm_json(self.TREE)
        cpu = sorted(r.temp_c for r in readings if r.kind == "cpu")
        gpu = [r.temp_c for r in readings if r.kind == "gpu"]
        self.assertEqual(cpu, [68.5, 70.0])
        self.assertEqual(gpu, [64.0])

    def test_sensor_from_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "data.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.TREE, fh)
            sensor = LibreHardwareMonitorSensor(path=path)
            self.assertTrue(sensor.available())
            readings = sensor.read()
            self.assertEqual(len(readings), 3)

    def test_missing_file_raises(self):
        sensor = LibreHardwareMonitorSensor(path="/nonexistent/data.json")
        self.assertFalse(sensor.available())
        with self.assertRaises(SensorError):
            sensor.read()

    def test_http_sensor_available_and_reads_on_any_os(self):
        # 3-B: the HTTP endpoint must work on Linux too (probe instead of OS check).
        payload = json.dumps(self.TREE).encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/data.json"
        try:
            sensor = LibreHardwareMonitorSensor(url=url)
            self.assertTrue(sensor.available())
            readings = sensor.read()
            self.assertEqual(len(readings), 3)
            sensors = detect_sensors(prefer=["lhm"], lhm_url=url)
            self.assertEqual(len(sensors), 1)
            self.assertIsInstance(sensors[0], LibreHardwareMonitorSensor)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    @unittest.skipIf(os.name == "nt", "Windows always reports LHM available")
    def test_http_sensor_unreachable_is_not_available(self):
        sensor = LibreHardwareMonitorSensor(url="http://127.0.0.1:9/data.json", timeout=0.5)
        self.assertFalse(sensor.available())
        self.assertEqual(detect_sensors(prefer=["lhm"], lhm_url=sensor.url), [])

    def test_detect_sensors_accepts_lhm_path(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "data.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.TREE, fh)
            sensors = detect_sensors(
                prefer=["lhm"], lhm_url="http://127.0.0.1:9/unused.json", lhm_path=path
            )
            self.assertEqual(len(sensors), 1)
            self.assertEqual(len(sensors[0].read()), 3)
            self.assertEqual(len(sensors[0].read()), 3)

    def test_auto_detect_on_linux_uses_lhm_path(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "data.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.TREE, fh)
            with mock.patch.object(os, "name", "posix"), \
                    mock.patch("thermal_governor.sensors.NvidiaSmiSensor.available", return_value=False), \
                    mock.patch("thermal_governor.sensors.LinuxSysfsSensor.available", return_value=False), \
                    mock.patch("thermal_governor.sensors.LmSensorsSensor.available", return_value=False):
                sensors = detect_sensors(lhm_path=path)
            self.assertTrue(any(isinstance(s, LibreHardwareMonitorSensor) for s in sensors))


class SysfsParseTest(unittest.TestCase):
    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_hwmon_and_thermal_zone(self):
        with tempfile.TemporaryDirectory() as td:
            hwroot = os.path.join(td, "hwmon")
            troot = os.path.join(td, "thermal")
            self._write(os.path.join(hwroot, "hwmon0", "name"), "coretemp\n")
            self._write(os.path.join(hwroot, "hwmon0", "temp1_input"), "54000\n")
            self._write(os.path.join(hwroot, "hwmon0", "temp1_label"), "Package id 0\n")
            self._write(os.path.join(hwroot, "hwmon0", "temp2_input"), "52000\n")
            self._write(os.path.join(hwroot, "hwmon0", "temp2_label"), "Core 0\n")
            self._write(os.path.join(hwroot, "hwmon1", "name"), "amdgpu\n")
            self._write(os.path.join(hwroot, "hwmon1", "temp1_input"), "61000\n")
            self._write(os.path.join(hwroot, "hwmon2", "name"), "nvme\n")
            self._write(os.path.join(hwroot, "hwmon2", "temp1_input"), "40000\n")
            self._write(os.path.join(troot, "thermal_zone0", "type"), "x86_pkg_temp\n")
            self._write(os.path.join(troot, "thermal_zone0", "temp"), "50000\n")
            self._write(os.path.join(troot, "thermal_zone1", "type"), "acpitz\n")
            self._write(os.path.join(troot, "thermal_zone1", "temp"), "30000\n")

            readings = parse_sysfs(hwroot, troot)
            cpu = sorted(r.temp_c for r in readings if r.kind == "cpu")
            gpu = [r.temp_c for r in readings if r.kind == "gpu"]
            self.assertEqual(cpu, [50.0, 52.0, 54.0])
            self.assertEqual(gpu, [61.0])
            self.assertFalse(any("nvme" in r.sensor or "acpitz" in r.sensor for r in readings))

    def test_empty_roots_return_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(parse_sysfs(os.path.join(td, "a"), os.path.join(td, "b")), [])

    def test_detect_unknown_backend_returns_empty(self):
        self.assertEqual(detect_sensors(prefer=["does-not-exist"]), [])


# --------------------------------------------------------------------------- #
# Policy & Governor
# --------------------------------------------------------------------------- #

class PolicyTest(unittest.TestCase):
    def test_defaults_match_documented_values(self):
        p = Policy()
        self.assertEqual(p.cpu.pause_c, 85.0)
        self.assertEqual(p.cpu.resume_c, 72.0)
        self.assertEqual(p.gpu.pause_c, 82.0)
        self.assertEqual(p.gpu.resume_c, 70.0)
        p.validate()

    def test_resume_must_be_below_pause(self):
        with self.assertRaises(ValueError):
            KindPolicy(75, 80, 85, 85).validate("cpu")

    def test_thresholds_must_ascend(self):
        with self.assertRaises(ValueError):
            KindPolicy(82, 80, 85, 70).validate("cpu")
        with self.assertRaises(ValueError):
            KindPolicy(75, 86, 85, 70).validate("cpu")

    def test_negative_hysteresis_rejected(self):
        with self.assertRaises(ValueError):
            Policy(hysteresis_c=-1.0).validate()


class GovernorTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.gov = Governor(clock=lambda: self.now)

    def feed(self, temp, kind="cpu"):
        self.now += 1.0
        return self.gov.update([Reading("t", kind, float(temp), "test")])

    def test_escalation_is_immediate(self):
        self.assertEqual(self.feed(74.9).level, Level.NORMAL)
        d = self.feed(75.0)
        self.assertEqual(d.level, Level.WARN)
        self.assertTrue(d.changed)
        self.assertEqual(self.feed(80.0).level, Level.THROTTLE)
        self.assertEqual(self.feed(85.0).level, Level.PAUSE)

    def test_pause_holds_until_resume_threshold(self):
        self.assertEqual(self.feed(90).level, Level.PAUSE)
        for t in (89, 85, 80, 75, 73, 72.1):
            d = self.feed(t)
            self.assertEqual(d.level, Level.PAUSE, f"should hold pause at {t}")
            self.assertFalse(d.changed)
        d = self.feed(72.0)
        self.assertEqual(d.level, Level.NORMAL)
        self.assertTrue(d.changed)
        self.assertIn("resume", " ".join(d.reasons))

    def test_pause_jumps_from_normal_on_spike(self):
        d = self.feed(95)
        self.assertEqual(d.previous, Level.NORMAL)
        self.assertEqual(d.level, Level.PAUSE)

    def test_throttle_hysteresis_steps_down(self):
        self.assertEqual(self.feed(80).level, Level.THROTTLE)
        self.assertEqual(self.feed(79).level, Level.THROTTLE)
        self.assertEqual(self.feed(78.1).level, Level.THROTTLE)  # needs <= 78
        self.assertEqual(self.feed(78.0).level, Level.WARN)
        self.assertEqual(self.feed(76).level, Level.WARN)
        self.assertEqual(self.feed(73.0).level, Level.NORMAL)

    def test_warn_hysteresis(self):
        self.assertEqual(self.feed(76).level, Level.WARN)
        self.assertEqual(self.feed(74).level, Level.WARN)
        self.assertEqual(self.feed(73).level, Level.NORMAL)

    def test_pause_to_throttle_when_other_kind_still_hot(self):
        self.gov.update([Reading("c", "cpu", 90.0, "t"), Reading("g", "gpu", 80.0, "t")])
        self.assertEqual(self.gov.level, Level.PAUSE)
        d = self.gov.update([Reading("c", "cpu", 72.0, "t"), Reading("g", "gpu", 80.0, "t")])
        self.assertEqual(d.level, Level.THROTTLE)
        self.assertEqual(d.kind_levels["cpu"], Level.NORMAL)
        self.assertEqual(d.kind_levels["gpu"], Level.THROTTLE)

    def test_uses_hottest_reading_per_kind(self):
        d = self.gov.update(
            [Reading("core0", "cpu", 60.0, "t"), Reading("pkg", "cpu", 86.0, "t"), Reading("gpu", "gpu", 50.0, "t")]
        )
        self.assertEqual(d.level, Level.PAUSE)
        self.assertEqual(d.max_temp_c, 86.0)

    def test_sensor_failure_holds_state(self):
        self.assertEqual(self.feed(90).level, Level.PAUSE)
        d = self.gov.update([])
        self.assertTrue(d.degraded)
        self.assertEqual(d.level, Level.PAUSE)
        self.assertFalse(d.changed)
        self.assertIn("holding previous state", " ".join(d.reasons))

    def test_implausible_readings_are_ignored(self):
        d = self.gov.update([Reading("bad", "cpu", 999.0, "t")])
        self.assertTrue(d.degraded)
        self.assertEqual(d.level, Level.NORMAL)

    def test_missing_kind_keeps_its_level(self):
        self.gov.update([Reading("g", "gpu", 83.0, "t")])
        self.assertEqual(self.gov.level, Level.PAUSE)
        d = self.gov.update([Reading("c", "cpu", 50.0, "t")])
        self.assertEqual(d.kind_levels["gpu"], Level.PAUSE)
        self.assertEqual(d.level, Level.PAUSE)

    def test_history_and_timestamps(self):
        self.feed(50)
        self.feed(90)
        self.assertEqual(len(self.gov.history), 2)
        self.assertEqual(self.gov.history[1].timestamp, 2.0)
        self.gov.reset()
        self.assertEqual(self.gov.level, Level.NORMAL)

    def test_decision_helpers(self):
        d = self.feed(86)
        self.assertEqual(d.mode, "paused")
        self.assertEqual(mode_for_level(Level.THROTTLE), "throttled")
        self.assertEqual(mode_for_level(Level.WARN), "running")
        self.assertEqual(level_name(2), "THROTTLE")
        payload = d.as_dict()
        json.dumps(payload)  # serializable
        self.assertEqual(payload["level"], "PAUSE")

    def test_invalid_policy_rejected_on_init(self):
        bad = Policy(cpu=KindPolicy(75, 80, 85, 90))
        with self.assertRaises(ValueError):
            Governor(bad)


# --------------------------------------------------------------------------- #
# Controller (targets, safety, real signals)
# --------------------------------------------------------------------------- #

class ProtectionTest(unittest.TestCase):
    def test_protected_name_normalisation(self):
        self.assertTrue(is_protected_name("systemd"))
        self.assertTrue(is_protected_name("EXPLORER.EXE"))
        self.assertTrue(is_protected_name("csrss.exe"))
        self.assertFalse(is_protected_name("python"))
        self.assertFalse(is_protected_name("blender.exe"))
        self.assertIn("systemd", PROTECTED_NAMES)

    def test_protected_name_kernel_thread_and_systemd_families(self):
        # 3-A: kernel threads and systemd units carry suffixes, so exact matching missed them.
        protected = [
            "kworker",
            "kworker/0:1-events",
            "kworker/u8:2",
            "kworker/12:2+events",
            "ksoftirqd/0",
            "migration/0",
            "watchdog/0",
            "rcu_sched",
            "rcu_preempt",
            "rcu_tasks_kthread",
            "systemd-resolved",
            "systemd-timesyncd",
            "systemd-networkd",
            "systemd-oomd",
            "systemd-journald",
        ]
        for name in protected:
            self.assertTrue(is_protected_name(name), name)
        for name in ("python", "blender", "worker", "my_systemd_tool", "mywatchdog"):
            self.assertFalse(is_protected_name(name), name)

    def test_controller_skips_kernel_threads_and_systemd_units(self):
        for name in (
            "kworker/0:1-events",
            "ksoftirqd/0",
            "migration/0",
            "watchdog/0",
            "systemd-resolved",
        ):
            c = ProcessController([ProcessInfo(pid=4242, name=name)], apply=False)
            self.assertEqual(c.targets, [], name)
            self.assertEqual(c.skipped[0][2], "protected: critical system process")
            self.assertEqual(c.reconcile("paused"), [], name)

    def test_self_and_ancestors_always_protected(self):
        guarded = get_self_and_ancestors()
        self.assertIn(os.getpid(), guarded)
        self.assertIn(1, guarded)

    def test_protected_target_is_refused_by_controller(self):
        c = ProcessController([ProcessInfo(pid=4242, name="systemd")], apply=False)
        self.assertEqual(c.targets, [])
        self.assertEqual(c.skipped[0][2], "protected: critical system process")
        self.assertEqual(c.reconcile("paused"), [])
        self.assertEqual(c.events, [])

    def test_self_pid_is_refused(self):
        c = ProcessController([ProcessInfo(pid=os.getpid(), name="python")], apply=False)
        self.assertEqual(c.targets, [])
        self.assertTrue("protected" in c.skipped[0][2])

    @unittest.skipIf(os.name == "nt", "POSIX helper process")
    def test_discover_targets_by_pid_and_name(self):
        child = subprocess.Popen(["sleep", "30"])
        try:
            found, skipped = discover_targets(pids=[child.pid])
            self.assertEqual([t.pid for t in found], [child.pid])
            self.assertEqual(skipped, [])

            found2, _ = discover_targets(names=["sleep"])
            self.assertIn(child.pid, [t.pid for t in found2])

            # Explicitly naming a protected process must skip it.
            found3, skipped3 = discover_targets(pids=[os.getpid()])
            self.assertEqual(found3, [])
            self.assertTrue(any(p == os.getpid() for p, _, _ in skipped3))

            missing, skipped_missing = discover_targets(pids=[99999999])
            self.assertEqual(missing, [])
            self.assertTrue(skipped_missing)
        finally:
            child.terminate()
            child.wait(timeout=5)


class DryRunControllerTest(unittest.TestCase):
    def test_dry_run_transitions_are_simulated_not_applied(self):
        targets = [ProcessInfo(pid=101, name="python"), ProcessInfo(pid=102, name="blender")]
        c = ProcessController(targets, apply=False)
        ev1 = c.reconcile("throttled")
        self.assertEqual([(e.action, e.pid, e.applied) for e in ev1],
                         [("throttle", 101, False), ("throttle", 102, False)])
        self.assertEqual(c.state_of(101), "throttled")

        ev2 = c.reconcile("paused")
        self.assertEqual([(e.action, e.pid, e.applied) for e in ev2],
                         [("pause", 101, False), ("pause", 102, False)])
        self.assertEqual(c.paused_pids, {101, 102})

        # Same mode again => no new events
        self.assertEqual(c.reconcile("paused"), [])

        ev3 = c.reconcile("running")
        self.assertEqual([(e.action, e.pid) for e in ev3], [("resume", 101), ("resume", 102)])
        self.assertEqual(c.state_of(101), "running")
        self.assertEqual(c.throttled_pids, set())

        # throttled -> running produces a restore event
        c.reconcile("throttled")
        ev_restore = c.reconcile("running")
        self.assertEqual([(e.action, e.pid) for e in ev_restore], [("restore", 101), ("restore", 102)])

        ev4 = c.reconcile("paused")
        self.assertEqual(len(ev4), 2)
        c.release_all()
        self.assertEqual(c.state_of(101), "running")
        self.assertEqual(c.paused_pids, set())

    def test_dry_run_throttle_pulse_is_planned_without_sleeping(self):
        c = ProcessController([ProcessInfo(pid=101, name="python")], apply=False)
        c.reconcile("throttled")
        start = time.monotonic()
        events = c.pulse_throttle(5.0)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)  # dry-run never sleeps
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].action, "throttle-pulse")
        self.assertFalse(events[0].applied)
        self.assertIn("dry-run", events[0].detail)

    def test_pulse_ignored_when_not_throttled(self):
        c = ProcessController([ProcessInfo(pid=101, name="python")], apply=False)
        c.reconcile("paused")
        self.assertEqual(c.pulse_throttle(5.0), [])

    def test_invalid_mode_rejected(self):
        c = ProcessController([], apply=False)
        with self.assertRaises(ValueError):
            c.reconcile("suspend-everything")

    def test_no_targets_is_noop(self):
        c = ProcessController([], apply=False)
        self.assertEqual(c.reconcile("paused"), [])
        c.release_all()

    def test_events_have_clock_timestamps(self):
        c = ProcessController([ProcessInfo(pid=7, name="python")], apply=False, clock=lambda: 12.5)
        c.reconcile("paused")
        self.assertEqual(c.events[0].timestamp, 12.5)
        json.dumps(c.events[0].as_dict())


@unittest.skipIf(os.name == "nt", "real SIGSTOP test is POSIX only")
class ApplyControllerTest(unittest.TestCase):
    def setUp(self):
        self.child = subprocess.Popen(["sleep", "30"])
        self.controller = ProcessController([ProcessInfo(pid=self.child.pid, name="sleep")], apply=True)

    def tearDown(self):
        try:
            self.controller.release_all()
        finally:
            if self.child.poll() is None:
                self.child.kill()
            self.child.wait(timeout=5)

    def _status(self):
        try:
            with open(f"/proc/{self.child.pid}/stat", "r", encoding="utf-8") as fh:
                data = fh.read()
            return data[data.rfind(")") + 2 :].split()[0]
        except OSError:
            return "gone"

    def _wait_state(self, states, timeout=1.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._status() in states:
                return self._status()
            time.sleep(0.01)
        return self._status()

    def test_pause_resume_real_process(self):
        self.assertEqual(self._status(), "S")
        events = self.controller.reconcile("paused")
        self.assertTrue(events and all(e.applied for e in events))
        self.assertIn(self._wait_state(("T", "t")), ("T", "t"))
        self.assertEqual(self.controller.paused_pids, {self.child.pid})

        self.controller.reconcile("running")
        self.assertIn(self._wait_state(("S", "R")), ("S", "R"))
        self.assertEqual(self.controller.paused_pids, set())

    def test_throttle_pulse_stops_then_resumes_real_process(self):
        import threading

        self.controller.reconcile("throttled")
        self.assertIn(self.child.pid, self.controller.throttled_pids)
        seen_paused = {"v": False}
        start = time.monotonic()
        t = threading.Thread(target=self.controller.pulse_throttle, args=(0.3,))
        t.start()
        deadline = time.monotonic() + 0.25
        while time.monotonic() < deadline:
            if self._status() in ("T", "t"):
                seen_paused["v"] = True
                break
            time.sleep(0.01)
        t.join(timeout=3)
        elapsed = time.monotonic() - start
        self.assertTrue(seen_paused["v"], "process should be SIGSTOPped during the throttle pulse")
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertIn(self._wait_state(("S", "R")), ("S", "R"))
        self.assertEqual(self.controller.paused_pids, set())

    def test_paused_stays_paused_until_resumed_then_throttle_rearms(self):
        self.controller.reconcile("paused")
        self.assertIn(self._wait_state(("T", "t")), ("T", "t"))
        self.controller.reconcile("throttled")
        self.assertEqual(self.controller.state_of(self.child.pid), "throttled")
        self.assertIn(self._wait_state(("S", "R")), ("S", "R"))
        self.controller.release_all()
        self.assertEqual(self.controller.state_of(self.child.pid), "running")
        self.assertIn(self._wait_state(("S", "R")), ("S", "R"))

    def test_release_all_after_process_exit_does_not_raise(self):
        self.controller.reconcile("paused")
        self.child.kill()
        self.child.wait(timeout=5)
        self.controller.release_all()  # must not raise
        self.controller.release_all()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

class CliSimulateTest(unittest.TestCase):
    def test_cpu_ramp_reaches_pause_and_recovers(self):
        code, out, err = run_cli(["simulate", "--profile", "cpu-ramp"])
        self.assertEqual(code, 0, err)
        self.assertIn("PAUSE", out)
        self.assertIn("NORMAL", out)
        self.assertIn("THROTTLE", out)
        self.assertIn("WARN", out)
        self.assertIn("transitions 4", out)
        self.assertIn("never touches processes", out)

    def test_json_output_structure(self):
        code, out, _ = run_cli(["simulate", "--temps", "50,90,72,60", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual([d["level"] for d in data], ["NORMAL", "PAUSE", "NORMAL", "NORMAL"])
        self.assertEqual(data[1]["previous"], "NORMAL")
        self.assertTrue(data[1]["changed"])

    def test_gpu_profile_uses_gpu_thresholds(self):
        code, out, _ = run_cli(["simulate", "--profile", "gpu-ramp"])
        self.assertEqual(code, 0)
        self.assertIn("gpu", out)
        self.assertIn("pause 82", out)
        self.assertIn("PAUSE", out)

    def test_apply_flag_changes_labels(self):
        code, out, _ = run_cli(["simulate", "--temps", "90,70", "--apply"])
        self.assertEqual(code, 0)
        self.assertIn("--apply (simulated)", out)
        self.assertIn("resume target", out)

    def test_invalid_thresholds_exit_2(self):
        code, _, err = run_cli(["simulate", "--cpu-pause", "70", "--cpu-resume", "75"])
        self.assertEqual(code, 2)
        self.assertIn("error:", err)

    def test_invalid_temps_exit_2(self):
        code, _, err = run_cli(["simulate", "--temps", "abc"])
        self.assertEqual(code, 2)
        self.assertIn("invalid --temps", err)

    def test_flap_profile_demonstrates_hysteresis(self):
        code, out, _ = run_cli(["simulate", "--profile", "flap", "--json"])
        self.assertEqual(code, 0)
        levels = [d["level"] for d in json.loads(out)]
        # 76°C enters WARN but 74-75°C do not drop out of it (warn 75 - hysteresis 2 = 73)
        self.assertEqual(levels[2], "WARN")
        self.assertEqual(levels[5], "WARN")
        self.assertEqual(levels[6], "WARN")


class CliStatusTest(unittest.TestCase):
    def test_status_mock_json(self):
        code, out, _ = run_cli(["status", "--mock", "cpu=70;gpu=83", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["mode"], "dry-run")
        self.assertEqual(data["decision"]["level"], "PAUSE")
        self.assertEqual(data["decision"]["kind_levels"]["gpu"], "PAUSE")
        self.assertEqual(data["decision"]["kind_levels"]["cpu"], "NORMAL")
        self.assertEqual(len(data["decision"]["readings"]), 2)

    def test_status_without_sensors_exits_1(self):
        with mock.patch("thermal_governor.cli.detect_sensors", return_value=[]):
            code, out, _ = run_cli(["status"])
        self.assertEqual(code, 1)
        self.assertIn("No supported temperature sensor", out)

    def test_status_verbose_text(self):
        code, out, _ = run_cli(["status", "--mock", "cpu=86"])
        self.assertEqual(code, 0)
        self.assertIn("Overall level", out)
        self.assertIn("PAUSE", out)
        self.assertIn("status never signals anything", out)

    def test_status_reports_skipped_protected_target(self):
        with mock.patch("thermal_governor.cli.discover_targets",
                        return_value=([], [(1, "systemd", "protected: critical system process")])):
            code, out, _ = run_cli(["status", "--mock", "cpu=50", "--pid", "1"])
        self.assertEqual(code, 0)
        self.assertIn("SKIPPED", out)
        self.assertIn("protected", out)

    def test_show_protected(self):
        code, out, _ = run_cli(["status", "--show-protected"])
        self.assertEqual(code, 0)
        self.assertIn("systemd", out.split())
        self.assertIn("csrss", out.split())

    def test_no_command_prints_help(self):
        code, out, _ = run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("usage:", out.lower())

    def test_version_flag(self):
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stdout(io.StringIO()) as out:
            main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn(__version__, out.getvalue())


class CliWatchTest(unittest.TestCase):
    def test_watch_mock_dry_run_no_targets(self):
        code, out, _ = run_cli(["watch", "--mock", "cpu=60,86,70", "--interval", "0", "--max-ticks", "3"])
        self.assertEqual(code, 0)
        self.assertIn("DRY-RUN", out)
        self.assertIn("PAUSE", out)
        self.assertIn("dry-run", out.lower())

    def test_watch_json_emits_one_object_per_tick(self):
        code, out, _ = run_cli(
            ["watch", "--mock", "cpu=50,90", "--interval", "0", "--max-ticks", "2", "--json"]
        )
        self.assertEqual(code, 0)
        lines = [json.loads(line) for line in out.strip().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["decision"]["level"], "PAUSE")
        self.assertEqual(lines[1]["mode"], "dry-run")

    @unittest.skipIf(os.name == "nt", "POSIX child process")
    def test_watch_dry_run_never_signals_child(self):
        child = subprocess.Popen(["sleep", "30"])
        try:
            code, out, _ = run_cli([
                "watch", "--mock", "cpu=90,70", "--interval", "0", "--max-ticks", "2", "--pid", str(child.pid)
            ])
            self.assertEqual(code, 0)
            self.assertIn("planned: pause", out)
            self.assertIn("planned: resume", out)
            self.assertIsNone(child.poll())  # still alive
            child.send_signal(signal.SIGCONT)
            time.sleep(0.05)
        finally:
            child.kill()
            child.wait(timeout=5)

    @unittest.skipIf(os.name == "nt", "POSIX child process")
    def test_watch_apply_pauses_then_resumes_child(self):
        child = subprocess.Popen(["sleep", "30"])
        try:
            code, out, _ = run_cli([
                "watch", "--mock", "cpu=90,90,70", "--interval", "0", "--max-ticks", "3",
                "--pid", str(child.pid), "--apply",
            ])
            self.assertEqual(code, 0, out)
            self.assertIn("APPLY (real signals enabled)", out)
            self.assertIn("APPLIED: pause", out)
            self.assertIn("APPLIED: resume", out)
            self.assertIn("all targeted processes resumed", out)
            # After exit the child must be running again and still alive.
            self.assertIsNone(child.poll())
            time.sleep(0.1)
            with open(f"/proc/{child.pid}/stat", "r", encoding="utf-8") as fh:
                data = fh.read()
            state = data[data.rfind(")") + 2 :].split()[0]
            self.assertNotIn(state, ("T", "t", "Z"))
        finally:
            child.kill()
            child.wait(timeout=5)

    def test_watch_without_sensors_exits_1(self):
        with mock.patch("thermal_governor.cli.detect_sensors", return_value=[]):
            code, _, err = run_cli(["watch", "--interval", "0", "--max-ticks", "1"])
        self.assertEqual(code, 1)
        self.assertIn("No supported temperature sensor", err)

    def test_watch_persistent_sensor_errors_exit_1(self):
        # 3-C: a sensor that fails on every tick must end watch with exit code 1.
        class DeadSensor(Sensor):
            name = "dead"

            def read(self):
                raise SensorError("sensor broke")

        with mock.patch("thermal_governor.cli.build_sensors", return_value=[DeadSensor()]):
            code, out, err = run_cli(["watch", "--interval", "0", "--max-ticks", "2"])
        self.assertEqual(code, 1)
        self.assertIn("sensor broke", out)
        self.assertIn("No sensor produced a valid reading", err)

    def test_watch_persistent_sensor_errors_exit_1_json(self):
        class DeadSensor(Sensor):
            name = "dead"

            def read(self):
                raise SensorError("sensor broke")

        with mock.patch("thermal_governor.cli.build_sensors", return_value=[DeadSensor()]):
            code, out, err = run_cli(["watch", "--interval", "0", "--max-ticks", "1", "--json"])
        self.assertEqual(code, 1)
        lines = [json.loads(line) for line in out.strip().splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0]["sensor_errors"])

    def test_mock_spec_errors(self):
        for spec in ("cpu", "cpu=", "disk=50", "cpu=abc"):
            code, _, err = run_cli(["watch", "--mock", spec, "--interval", "0", "--max-ticks", "1"])
            self.assertEqual(code, 2, spec)
            self.assertIn("error:", err)

    def test_parser_default_is_dry_run(self):
        args = build_parser().parse_args(["watch"])
        self.assertFalse(args.apply)
        self.assertEqual(args.interval, 2.0)
        self.assertEqual(args.throttle_duty, 0.5)

    @unittest.skipIf(os.name == "nt", "POSIX child process")
    def test_watch_apply_throttle_pulses_child(self):
        child = subprocess.Popen(["sleep", "30"])
        try:
            code, out, _ = run_cli([
                "watch", "--mock", "cpu=81", "--interval", "0.2", "--throttle-duty", "0.5",
                "--max-ticks", "2", "--pid", str(child.pid), "--apply",
            ])
            self.assertEqual(code, 0, out)
            self.assertIn("throttle-pulse", out)
            self.assertIn("APPLIED", out)
            self.assertIsNone(child.poll())
        finally:
            child.kill()
            child.wait(timeout=5)

    def test_watch_rejects_invalid_throttle_duty(self):
        code, _, err = run_cli(["watch", "--mock", "cpu=50", "--throttle-duty", "1.5"])
        self.assertEqual(code, 2)
        self.assertIn("--throttle-duty", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
