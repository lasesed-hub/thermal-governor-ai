"""Sensor abstraction layer.

Every sensor returns one or more :class:`Reading` objects.  A sensor never
raises anything other than :class:`SensorError`; callers decide how to degrade
gracefully (the governor keeps its last state when a sensor goes dark).

Supported back-ends (all optional, auto-detected):

* ``nvidia-smi``                                  — NVIDIA GPUs (Windows / Linux)
* ``/sys/class/hwmon`` + ``/sys/class/thermal``   — Linux CPU / GPU hwmon
* ``lm-sensors`` (``sensors -j``)                 — Linux fallback
* ``LibreHardwareMonitor`` JSON (HTTP or file)    — Windows CPU / GPU
* ``psutil.sensors_temperatures()``               — best-effort fallback
* :class:`MockSensor`                             — scripted temperatures for tests and demos
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterable, List, Optional, Sequence, Union

__all__ = [
    "Reading",
    "SensorError",
    "Sensor",
    "MockSensor",
    "NvidiaSmiSensor",
    "LinuxSysfsSensor",
    "LmSensorsSensor",
    "PsutilSensor",
    "LibreHardwareMonitorSensor",
    "parse_nvidia_smi",
    "parse_lm_sensors_json",
    "parse_lhm_json",
    "parse_sysfs",
    "detect_sensors",
]

VALID_KINDS = ("cpu", "gpu")

# Chip / zone names that clearly belong to a CPU or a GPU.
_CPU_CHIP_HINTS = (
    "coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal", "soc_thermal",
    "soc-thermal", "x86_pkg_temp", "cpu", "acpitz", "k8temp", "via_cputemp",
)
_GPU_CHIP_HINTS = (
    "amdgpu", "nouveau", "radeon", "i915", "nvidia", "gpu", "ddr5", "simple_gpu",
)
_IGNORED_CHIP_HINTS = ("nvme", "drivetemp", "iwlwifi", "mt7921", "bat", "battery", "acpitz_")


class SensorError(RuntimeError):
    """Raised when a sensor cannot produce a trustworthy reading."""


@dataclass(frozen=True)
class Reading:
    """A single temperature sample."""

    sensor: str      # human readable sensor name, e.g. "Package id 0"
    kind: str        # "cpu" or "gpu"
    temp_c: float    # degrees Celsius
    source: str      # back-end id, e.g. "coretemp", "nvidia-smi", "mock"

    def as_dict(self) -> dict:
        return {
            "sensor": self.sensor,
            "kind": self.kind,
            "temp_c": self.temp_c,
            "source": self.source,
        }


class Sensor:
    """Base class for all sensors."""

    name: str = "sensor"
    source: str = "sensor"

    def read(self) -> List[Reading]:  # pragma: no cover - interface
        raise NotImplementedError

    def available(self) -> bool:
        return True


def _classify_chip(chip: str) -> Optional[str]:
    """Map a hwmon/lm-sensors chip name to 'cpu' / 'gpu' / None."""
    low = chip.lower()
    if any(h in low for h in _IGNORED_CHIP_HINTS):
        return None
    if any(h in low for h in _GPU_CHIP_HINTS):
        return "gpu"
    if any(h in low for h in _CPU_CHIP_HINTS):
        return "cpu"
    return None


def _classify_label(label: str) -> Optional[str]:
    low = label.lower()
    if any(k in low for k in ("gpu", "graphics", "vram")):
        return "gpu"
    if any(k in low for k in ("package", "core", "tctl", "tdie", "cpu", "k8", "soc")):
        return "cpu"
    return None


class MockSensor(Sensor):
    """Scripted sensor.

    ``temps`` is either a sequence of numbers (consumed in order, the last value
    repeats once exhausted) or a zero-argument callable returning a number or
    ``None`` (``None`` simulates a sensor failure).
    """

    def __init__(
        self,
        name: str = "mock",
        temps: Union[Sequence[float], Callable[[], Optional[float]]] = (60.0,),
        kind: str = "cpu",
        source: str = "mock",
        sensor_name: str = "Mock sensor",
    ) -> None:
        if kind not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}, got {kind!r}")
        self.name = name
        self.kind = kind
        self.source = source
        self.sensor_name = sensor_name
        if callable(temps):
            self._fn: Optional[Callable[[], Optional[float]]] = temps
            self._seq: List[float] = []
        else:
            seq = [float(t) for t in temps]
            if not seq:
                raise ValueError("MockSensor needs at least one temperature")
            self._fn = None
            self._seq = seq
        self._idx = 0
        self.read_count = 0

    def read(self) -> List[Reading]:
        self.read_count += 1
        if self._fn is not None:
            value = self._fn()
        else:
            value = self._seq[min(self._idx, len(self._seq) - 1)]
            self._idx += 1
        if value is None:
            raise SensorError(f"{self.name}: simulated sensor failure")
        return [Reading(self.sensor_name, self.kind, round(float(value), 1), self.source)]


# --------------------------------------------------------------------------- #
# NVIDIA (nvidia-smi)
# --------------------------------------------------------------------------- #

def parse_nvidia_smi(text: str) -> List[Reading]:
    """Parse ``nvidia-smi --query-gpu=index,name,temperature.gpu --format=csv,noheader,nounits``."""
    readings: List[Reading] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        index, name = parts[0], ",".join(parts[1:-1]).strip()
        temp_str = parts[-1]
        if not re.match(r"^-?\d+(\.\d+)?$", temp_str):
            # "[N/A]" or "[Not Supported]" — GPU present but temperature unavailable
            continue
        temp = float(temp_str)
        if not (-40.0 <= temp <= 200.0):
            continue
        readings.append(
            Reading(
                sensor=f"GPU{index} {name}".strip(),
                kind="gpu",
                temp_c=round(temp, 1),
                source="nvidia-smi",
            )
        )
    return readings


class NvidiaSmiSensor(Sensor):
    name = "nvidia-smi"
    source = "nvidia-smi"

    def __init__(self, binary: str = "nvidia-smi", timeout: float = 3.0) -> None:
        self.binary = binary
        self.timeout = timeout

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def read(self) -> List[Reading]:
        if not self.available():
            raise SensorError("nvidia-smi not found on PATH")
        try:
            proc = subprocess.run(
                [
                    self.binary,
                    "--query-gpu=index,name,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise SensorError(f"nvidia-smi failed: {exc}") from exc
        if proc.returncode != 0:
            raise SensorError(f"nvidia-smi exited with {proc.returncode}: {proc.stderr.strip()[:200]}")
        readings = parse_nvidia_smi(proc.stdout)
        if not readings:
            raise SensorError("nvidia-smi returned no numeric GPU temperatures")
        return readings


# --------------------------------------------------------------------------- #
# Linux sysfs (hwmon + thermal zones)
# --------------------------------------------------------------------------- #

def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def parse_sysfs(
    hwmon_root: str = "/sys/class/hwmon",
    thermal_root: str = "/sys/class/thermal",
) -> List[Reading]:
    """Read temperatures from hwmon and thermal_zone sysfs trees."""
    readings: List[Reading] = []

    for hw in sorted(glob.glob(os.path.join(hwmon_root, "hwmon*"))):
        chip = _read_text(os.path.join(hw, "name")) or os.path.basename(hw)
        kind = _classify_chip(chip)
        if kind is None:
            # Unknown chip: only accept if an explicit label tells us what it is
            pass
        for temp_file in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
            raw = _read_text(temp_file)
            if not re.match(r"^-?\d+(\.\d+)?$", raw):
                continue
            value = float(raw)
            # hwmon temperatures are millidegrees Celsius (occasionally plain degrees)
            celsius = value / 1000.0 if abs(value) > 200 else value
            if not (-40.0 <= celsius <= 200.0):
                continue
            idx = os.path.basename(temp_file).replace("temp", "").replace("_input", "")
            label = _read_text(os.path.join(hw, f"temp{idx}_label"))
            reading_kind = _classify_label(label) if label else None
            final_kind = reading_kind or kind
            if final_kind is None:
                continue
            # Skip obvious non-CPU/GPU rails from mixed chips (e.g. "temp1" of acpitz)
            if chip.lower().startswith("acpitz") and not label:
                continue
            sensor_name = f"{label} ({chip})" if label else f"{chip} temp{idx}"
            readings.append(
                Reading(
                    sensor=sensor_name,
                    kind=final_kind,
                    temp_c=round(celsius, 1),
                    source=chip,
                )
            )

    for zone in sorted(glob.glob(os.path.join(thermal_root, "thermal_zone*"))):
        ztype = _read_text(os.path.join(zone, "type"))
        raw = _read_text(os.path.join(zone, "temp"))
        if not ztype or not re.match(r"^-?\d+(\.\d+)?$", raw):
            continue
        value = float(raw)
        celsius = value / 1000.0 if abs(value) >= 1000 else value
        if not (-40.0 <= celsius <= 200.0):
            continue
        low = ztype.lower()
        if any(h in low for h in _GPU_CHIP_HINTS):
            kind = "gpu"
        elif any(h in low for h in ("cpu", "soc", "x86_pkg", "pkg_temp", "bigcore", "littlecore")):
            kind = "cpu"
        else:
            continue
        readings.append(
            Reading(
                sensor=f"{ztype} ({os.path.basename(zone)})",
                kind=kind,
                temp_c=round(celsius, 1),
                source="thermal_zone",
            )
        )

    return _dedupe(readings)


class LinuxSysfsSensor(Sensor):
    name = "sysfs"
    source = "sysfs"

    def __init__(self, hwmon_root: str = "/sys/class/hwmon", thermal_root: str = "/sys/class/thermal") -> None:
        self.hwmon_root = hwmon_root
        self.thermal_root = thermal_root

    def available(self) -> bool:
        return os.path.isdir(self.hwmon_root) or os.path.isdir(self.thermal_root)

    def read(self) -> List[Reading]:
        readings = parse_sysfs(self.hwmon_root, self.thermal_root)
        if not readings:
            raise SensorError("no CPU/GPU temperature found in sysfs")
        return readings


# --------------------------------------------------------------------------- #
# lm-sensors (sensors -j)
# --------------------------------------------------------------------------- #

def parse_lm_sensors_json(data: dict) -> List[Reading]:
    """Parse the JSON emitted by ``sensors -j`` (libsensors)."""
    readings: List[Reading] = []
    if not isinstance(data, dict):
        return readings
    for chip, features in data.items():
        if not isinstance(features, dict):
            continue
        chip_kind = _classify_chip(chip.split("-")[0])
        for feature, values in features.items():
            if not isinstance(values, dict):
                continue
            for key, val in values.items():
                if not key.endswith("_input") or "temp" not in key:
                    continue
                if not isinstance(val, (int, float)):
                    continue
                celsius = float(val)
                if not (-40.0 <= celsius <= 200.0):
                    continue
                kind = _classify_label(feature) or chip_kind
                if kind is None:
                    continue
                readings.append(
                    Reading(
                        sensor=f"{feature} ({chip.split('-')[0]})",
                        kind=kind,
                        temp_c=round(celsius, 1),
                        source="lm-sensors",
                    )
                )
    return _dedupe(readings)


class LmSensorsSensor(Sensor):
    name = "lm-sensors"
    source = "lm-sensors"

    def __init__(self, binary: str = "sensors", timeout: float = 3.0) -> None:
        self.binary = binary
        self.timeout = timeout

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def read(self) -> List[Reading]:
        if not self.available():
            raise SensorError("sensors binary not found")
        try:
            proc = subprocess.run(
                [self.binary, "-j"], capture_output=True, text=True, timeout=self.timeout, check=False
            )
            data = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            raise SensorError(f"lm-sensors failed: {exc}") from exc
        readings = parse_lm_sensors_json(data)
        if not readings:
            raise SensorError("lm-sensors returned no CPU/GPU temperatures")
        return readings


# --------------------------------------------------------------------------- #
# psutil fallback
# --------------------------------------------------------------------------- #

class PsutilSensor(Sensor):
    name = "psutil"
    source = "psutil"

    def available(self) -> bool:
        try:
            import psutil  # type: ignore

            return hasattr(psutil, "sensors_temperatures") and bool(psutil.sensors_temperatures())
        except Exception:  # pragma: no cover - depends on host
            return False

    def read(self) -> List[Reading]:
        try:
            import psutil  # type: ignore

            raw = psutil.sensors_temperatures()
        except Exception as exc:  # pragma: no cover - depends on host
            raise SensorError(f"psutil sensors unavailable: {exc}") from exc
        readings: List[Reading] = []
        for chip, entries in (raw or {}).items():
            kind = _classify_chip(chip)
            for entry in entries:
                label = getattr(entry, "label", "") or chip
                value = getattr(entry, "current", None)
                if value is None or not (-40.0 <= float(value) <= 200.0):
                    continue
                final_kind = _classify_label(label) or kind
                if final_kind is None:
                    continue
                readings.append(
                    Reading(
                        sensor=f"{label} ({chip})",
                        kind=final_kind,
                        temp_c=round(float(value), 1),
                        source="psutil",
                    )
                )
        if not readings:
            raise SensorError("psutil returned no CPU/GPU temperatures")
        return _dedupe(readings)


# --------------------------------------------------------------------------- #
# LibreHardwareMonitor (Windows) — HTTP JSON or file
# --------------------------------------------------------------------------- #

def parse_lhm_json(tree: dict) -> List[Reading]:
    """Walk a LibreHardwareMonitor ``data.json`` tree and collect temperatures."""
    readings: List[Reading] = []

    def walk(node: dict) -> None:
        if not isinstance(node, dict):
            return
        text = str(node.get("Text", "") or "")
        sensor_type = str(node.get("SensorType", "") or "")
        value = str(node.get("Value", "") or "")
        if sensor_type == "Temperature":
            match = re.search(r"-?\d+(?:\.\d+)?", value)
            if match:
                celsius = float(match.group(0))
                if -40.0 <= celsius <= 200.0:
                    low = text.lower()
                    if any(k in low for k in ("gpu", "graphics")):
                        kind = "gpu"
                    elif any(k in low for k in ("cpu", "package", "core", "tctl", "tdie")):
                        kind = "cpu"
                    else:
                        kind = None
                    if kind is not None:
                        readings.append(
                            Reading(
                                sensor=f"{text} (LibreHardwareMonitor)",
                                kind=kind,
                                temp_c=round(celsius, 1),
                                source="LibreHardwareMonitor",
                            )
                        )
        for child in node.get("Children", []) or []:
            walk(child)

    walk(tree)
    return _dedupe(readings)


class LibreHardwareMonitorSensor(Sensor):
    name = "LibreHardwareMonitor"
    source = "LibreHardwareMonitor"

    def __init__(
        self,
        url: str = "http://127.0.0.1:8085/data.json",
        path: Optional[str] = None,
        timeout: float = 2.0,
    ) -> None:
        self.url = url
        self.path = path
        self.timeout = timeout

    def _load(self) -> dict:
        if self.path:
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    return json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                raise SensorError(f"cannot read LibreHardwareMonitor file: {exc}") from exc
        try:
            req = urllib.request.Request(self.url, headers={"User-Agent": "thermal-governor-ai"})
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - localhost only
                payload = resp.read().decode("utf-8", errors="replace")
            return json.loads(payload)
        except Exception as exc:
            raise SensorError(f"cannot fetch LibreHardwareMonitor JSON: {exc}") from exc

    def available(self) -> bool:
        if self.path:
            return os.path.isfile(self.path)
        if os.name == "nt":
            return True  # auto-probe on Windows (server at self.url)
        # Linux/macOS: the HTTP JSON endpoint works anywhere LibreHardwareMonitor
        # (or a compatible exporter) serves it, so probe the URL instead of
        # refusing by OS.
        return self._probe_http()

    def _probe_http(self) -> bool:
        try:
            req = urllib.request.Request(
                self.url, headers={"User-Agent": "thermal-governor-ai"}
            )
            with urllib.request.urlopen(req, timeout=min(self.timeout, 1.0)) as resp:  # noqa: S310 - user-configured URL
                status = getattr(resp, "status", 200)
                return 200 <= int(status) < 300
        except Exception:
            return False

    def read(self) -> List[Reading]:
        readings = parse_lhm_json(self._load())
        if not readings:
            raise SensorError("LibreHardwareMonitor JSON has no CPU/GPU temperatures")
        return readings


def _dedupe(readings: Iterable[Reading]) -> List[Reading]:
    seen = set()
    out: List[Reading] = []
    for r in readings:
        key = (r.sensor, r.kind, r.temp_c)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def detect_sensors(
    prefer: Optional[Sequence[str]] = None,
    lhm_url: str = "http://127.0.0.1:8085/data.json",
    lhm_path: Optional[str] = None,
) -> List[Sensor]:
    """Return the sensors that make sense on this machine.

    ``prefer`` optionally restricts the list to named back-ends
    (``nvidia-smi``, ``sysfs``, ``lm-sensors``, ``psutil``, ``lhm``).
    ``lhm_path`` points at a local LibreHardwareMonitor ``data.json`` file
    (works on Linux too); otherwise ``lhm_url`` is fetched over HTTP.
    """
    candidates: List[Sensor] = []
    if prefer:
        wanted = [p.strip().lower() for p in prefer if p.strip()]
        if "nvidia-smi" in wanted:
            candidates.append(NvidiaSmiSensor())
        if "sysfs" in wanted:
            candidates.append(LinuxSysfsSensor())
        if "lm-sensors" in wanted:
            candidates.append(LmSensorsSensor())
        if "psutil" in wanted:
            candidates.append(PsutilSensor())
        if "lhm" in wanted or "librehardwaremonitor" in wanted:
            candidates.append(LibreHardwareMonitorSensor(url=lhm_url, path=lhm_path))
        return [c for c in candidates if c.available()]

    chosen: List[Sensor] = []
    nvidia = NvidiaSmiSensor()
    if nvidia.available():
        chosen.append(nvidia)

    lhm = LibreHardwareMonitorSensor(url=lhm_url, path=lhm_path)
    if os.name == "nt" or lhm_path:
        if lhm.available():
            chosen.append(lhm)
    else:
        sysfs = LinuxSysfsSensor()
        if sysfs.available():
            try:
                if sysfs.read():
                    chosen.append(sysfs)
            except SensorError:
                pass
        have_cpu = any(getattr(c, "source", "") == "sysfs" for c in chosen)
        if not have_cpu:
            lm = LmSensorsSensor()
            if lm.available():
                chosen.append(lm)
        if not chosen:
            # No native Linux sensors: accept an LHM HTTP endpoint if one is serving.
            if lhm.available():
                chosen.append(lhm)

    if not chosen:
        p = PsutilSensor()
        if p.available():
            chosen.append(p)
    return chosen
