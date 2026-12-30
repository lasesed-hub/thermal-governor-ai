# 🌡️ thermal-governor-ai

**CPU / GPU 온도를 실시간 감시해 임계 온도에 닿으면 AI 추론·렌더링 작업을 자동으로 감속·일시정지하고, 식으면 알아서 재개하는 초경량 Python CLI 가디언**

*Zero-dependency Python 3 CLI guardian that watches CPU/GPU temperatures and throttles or pauses targeted AI/render jobs (dry-run by default), then resumes them automatically after cooling.*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](#-기술-스택)
[![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](#-기술-스택)
[![Tests: 82 passing](https://img.shields.io/badge/tests-82%20passing-success.svg)](#-테스트)
[![Dry-run by default](https://img.shields.io/badge/signals-dry--run%20by%20default-orange.svg)](#-안전-설계-중요)

**핵심 3줄 · Key features**
- `WARN → THROTTLE → PAUSE → 자동 재개` 히스테리시스 상태 제어 (기본값은 항상 `--dry-run`)
- `--pid` / `--name`으로 타겟 지정, 시스템 핵심 프로세스·가디언 자신은 보호 목록으로 절대 건드리지 않음
- `simulate`로 하드웨어 없이 상태 전이 체험, 종료 시 멈춘 프로세스는 `SIGCONT`로 자동 복구

**복붙 퀵스타트 · Quick start (30초)**
```bash
git clone https://github.com/lasesed-hub/thermal-governor-ai.git && cd thermal-governor-ai
python3 thermal_governor.py simulate --profile cpu-ramp
python3 thermal_governor.py watch --name 'python*'   # dry-run (실제 보호: --apply)
```

---

## 한눈에 보기 (한국어)

**thermal-governor-ai**는 장시간 AI 학습·추론·렌더링으로 CPU/GPU가 끓어오르는 것을 막는 **표준 라이브러리 전용(의존성 0) Python 3 CLI**입니다.
온도가 오르면 단계별로 반응합니다: 🟡 **WARN**(경고만) → 🟠 **THROTTLE**(지정한 작업 프로세스를 간헐적으로 멈춰 CPU 점유를 낮춤) → 🔴 **PAUSE**(작업을 멈춤) → 온도가 `resume` 값 아래로 떨어지면 **자동 재개**.

- 🛑 **기본값은 항상 `--dry-run`**: `--apply`를 명시하지 않으면 어떤 시그널도 보내지 않습니다. 먼저 시뮬레이션으로 안전하게 확인하세요.
- 🎯 **타겟 지정 필수**: `--pid 1234` 또는 `--name 'python*'`로 지목한 작업만 다룹니다. 아무것도 지정하지 않으면 온도 관찰만 합니다.
- 🛡️ **보호 목록 내장**: `systemd`, 커널 스레드, `Xorg`, `explorer.exe`, `csrss`, `lsass` 등 시스템 핵심 프로세스와 **가디언 자신·부모 프로세스 계열**은 절대 건드리지 않습니다.
- ↩️ **종료 시 자동 복구**: `Ctrl+C` / `SIGTERM` / 오류로 끝나도 멈춰 둔 프로세스를 `finally`에서 반드시 `SIGCONT`로 재개합니다.
- 📉 **히스테리시스**: PAUSE는 `resume` 온도 이하로 내려와야만 풀리고, WARN/THROTTLE은 임계값보다 `hysteresis`(기본 2 °C)만큼 더 내려가야 단계가 내려갑니다. 경계에서의 상태 깜빡임(flapping)을 막습니다.
- 🧪 **하드웨어 없이 체험**: `simulate` 명령으로 온도 프로파일을 넣어 상태 전이를 그대로 볼 수 있습니다.
- 🔒 **100% 로컬·텔레메트리 없음**: 온도는 이 컴퓨터에서만 읽고, 네트워크 요청은 선택적 LibreHardwareMonitor 로컬 JSON(`127.0.0.1:8085`) 외에는 하지 않습니다.

### At a glance (English)

**thermal-governor-ai** is a zero-dependency Python 3 CLI guardian that watches CPU/GPU temperatures in real time and, **only when you pass `--apply`**, protects your machine from long AI inference or render jobs. It escalates 🟡 **WARN** → 🟠 **THROTTLE** (duty-cycle pausing of the targeted workers) → 🔴 **PAUSE** (workers stay stopped) and automatically resumes them once temperatures fall below the `resume` threshold. Hysteresis prevents flapping, critical system processes (and the governor itself) are hard-coded as untouchable, and everything paused is resumed on exit, `Ctrl+C`, or crash. The default is a read-only **dry-run**; `simulate` lets you try the state machine with no sensors at all.

---

## 🤔 왜 필요한가요?

- 로컬 LLM 추론, Stable Diffusion, Blender, ffmpeg 인코딩, 모델 학습을 돌리면 GPU/CPU 온도가 90 °C를 넘기기 쉽습니다. 그대로 두면 **열 스로틀링으로 오히려 느려지거나**, 심하면 셧다운·손상으로 이어집니다.
- 기존 해결책(Bazzite/Razer Cortex, TLP, 커스텀 스크립트)은 특정 배포판·데스크톱에 묶여 있거나, "어느 프로세스를 멈춰야 하는지"를 세밀하게 고르지 못합니다.
- thermal-governor-ai는 **"내가 돌리는 작업만"** 골라서, **안전하게, 확인 가능한 방식으로** 멈추고 재개합니다.

---

## 🚀 빠른 시작

요구 사항: **Python 3.9+** (표준 라이브러리만 사용, 추가 설치 없음). `psutil`은 선택 사항입니다(있으면 Windows 프로세스 제어와 이름 검색에 사용).

```bash
git clone https://github.com/lasesed-hub/thermal-governor-ai.git
cd thermal-governor-ai

# 1) 하드웨어 없이 동작 확인
python3 thermal_governor.py simulate --profile cpu-ramp

# 2) 이 PC의 현재 온도와 단계 확인 (읽기 전용)
python3 thermal_governor.py status

# 3) 드라이런: 시그널은 전혀 보내지 않고 계획만 출력
python3 thermal_governor.py watch --name 'python*'

# 4) 실제 보호 시작 (지정한 작업에만 시그널 전송)
python3 thermal_governor.py watch --name 'python*' --apply
# 또는 PID로 지정
python3 thermal_governor.py watch --pid 1234 --interval 2 --apply
```

### 작업을 감싸서 실행하기 (예시)

```bash
# 백그라운드로 내 작업을 시작하고, 그 PID만 가디언으로 감싼다
python3 train.py &
JOB_PID=$!
python3 thermal_governor.py watch --pid "$JOB_PID" --apply --log governor.log
```

가디언이 `PAUSE`에 들어가면 `$JOB_PID`는 `SIGSTOP` 상태가 되고, 온도가 `--cpu-resume`(기본 72 °C) 아래로 내려오면 `SIGCONT`로 이어서 실행됩니다. 가디언을 끄면(`Ctrl+C`) 멈춰 있던 작업을 재개한 뒤 종료합니다.

> 💡 **Windows**: `psutil`을 설치(`pip install psutil`)하고, CPU/GPU 온도 센서용으로 [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)를 실행해 **Options → Remote Web Server → Run** (`http://127.0.0.1:8085/data.json`)을 켜 두세요. NVIDIA GPU는 `nvidia-smi`만으로도 읽습니다.

---

## 🌡️ 센서 백엔드

| 백엔드 | OS | 읽는 대상 | 비고 |
|---|---|---|---|
| `nvidia-smi` | Windows · Linux | NVIDIA GPU 온도 | 드라이버만 있으면 별도 설치 없음 |
| `sysfs` (`/sys/class/hwmon`, `/sys/class/thermal`) | Linux | CPU (`coretemp`, `k10temp`, `x86_pkg_temp` …), GPU (`amdgpu`, `nouveau` …) | 자동 감지 |
| `lm-sensors` (`sensors -j`) | Linux | 위와 동일 (sysfs로 못 찾을 때 대체) | `lm-sensors` 패키지 필요 |
| `LibreHardwareMonitor` JSON | Windows · Linux · macOS | CPU Package/Core, GPU Core | HTTP(`127.0.0.1:8085`, `--lhm-url`) 또는 로컬 `data.json` 파일(`--lhm-path`). Windows가 아닌 OS에서는 HTTP 엔드포인트를 실제로 응답하는지 확인한 뒤 사용합니다(자동 감지는 Linux 네이티브 센서가 없을 때만, `--lhm-path`를 주면 바로 사용). |
| `psutil` | 크로스 플랫폼 | 가능한 경우 온도 센서 | 최후의 대체 수단 |
| `mock` | 전부 | `--mock 'cpu=60,90,70;gpu=70,83'` 스크립트 | 데모·테스트용 |

`--sensor nvidia-smi --sensor sysfs`처럼 백엔드를 제한할 수 있고, 같은 종류(CPU/GPU)에 센서가 여러 개면 **가장 뜨거운 값**을 사용합니다.
센서가 응답하지 않으면(값이 `None`, 프로세스 오류, 플러그인 문제) **이전 단계를 그대로 유지**합니다 — 데이터가 없다고 해서 작업을 재개하거나 더 조이지 않습니다.

---

## ⚙️ 제어 정책 (기본값)

| 단계 | CPU (°C) | GPU (°C) | 하는 일 |
|---|---:|---:|---|
| 🟢 `NORMAL` | < 75 | < 72 | 관찰만 |
| 🟡 `WARN` | ≥ 75 | ≥ 72 | 로그 경고만, 프로세스는 그대로 |
| 🟠 `THROTTLE` | ≥ 80 | ≥ 77 | 타겟을 주기 구간의 일부(기본 50 %)만큼 멈췄다 재개 (듀티사이클 감속) |
| 🔴 `PAUSE` | ≥ 85 | ≥ 82 | 타겟을 `SIGSTOP`(Windows: suspend) — 계속 멈춤 |
| ↩️ 재개 | ≤ 72 | ≤ 70 | `SIGCONT`(Windows: resume) 후 `NORMAL` |

- **상승은 즉시**: 50 °C에서 90 °C로 튀어도 한 번에 `PAUSE`로 갑니다.
- **하강은 신중하게(히스테리시스)**:
  - `PAUSE` → `resume` 이하에서만 해제 (예: CPU 72 °C, GPU 70 °C). 그 사이 온도는 `PAUSE` 유지.
  - `THROTTLE` → `throttle − hysteresis` 이하에서 한 단계 내려감 (CPU 80 → 78, GPU 77 → 75).
  - `WARN` → `warn − hysteresis` 이하에서 `NORMAL` (CPU 75 → 73, GPU 72 → 70).
- **CPU·GPU 동시 감시**: 둘 중 더 위험한 단계를 따릅니다. 예를 들어 CPU가 식어 `PAUSE`가 풀렸는데 GPU가 아직 80 °C라면 `PAUSE`가 아니라 `THROTTLE`로 내려갑니다.
- 모든 임계값은 CLI로 바꿀 수 있습니다: `--cpu-warn --cpu-throttle --cpu-pause --cpu-resume --gpu-warn --gpu-throttle --gpu-pause --gpu-resume --hysteresis` (검증: `resume < pause`, `warn < throttle < pause`).

### 상태 흐름

```
             ≥warn            ≥throttle           ≥pause
  NORMAL ───────────▶ WARN ───────────▶ THROTTLE ─────────▶ PAUSE
    ▲                  │  ≤warn−hyst      │  ≤throttle−hyst   │
    └──────────────────┴──────────────────┘                   │
    ◀─────────────────────────────────────────────────────────┘
                           ≤resume  (cooled down — auto resume)
```

---

## 🛡️ 안전 설계 (중요)

| 안전장치 | 내용 |
|---|---|
| **드라이런 기본값** | `--apply` 없이는 `SIGSTOP`/`SIGCONT`를 절대 보내지 않습니다. `watch`는 무엇을 *할지*만 출력합니다. |
| **타겟 명시 필수** | `--pid` / `--name`을 주지 않으면 타겟이 없어 아무 일도 하지 않습니다. |
| **시스템 프로세스 보호** | `init`, `systemd` 및 `systemd-*` 유닛(`systemd-resolved`·`systemd-timesyncd` 등), 커널 스레드 계열(`kworker*` — `kworker/0:1-events` 포함, `ksoftirqd*`, `migration*`, `watchdog*`, `rcu_*`, `kswapd*` …), `Xorg`/`Xwayland`, `gnome-shell`, `plasmashell`, `sshd`, `NetworkManager`, Windows의 `System`, `csrss`, `winlogon`, `lsass`, `services`, `svchost`, `explorer`, `dwm`, `MsMpEng` 등은 정확한 이름과 글롭 패턴으로 매칭해 이름으로 지목해도 건너뜁니다. 전체 목록·패턴: `python3 thermal_governor.py status --show-protected` |
| **자기 보호** | 가디언 자신, 부모 셸, 조상 프로세스 체인은 항상 보호 대상입니다(자기가 자기를 멈추는 일 불가). |
| **종료 시 자동 재개** | 정상 종료·`Ctrl+C`·`SIGTERM`·예외 모두 `finally`에서 멈춘 타겟을 재개합니다. 가디언이 강제 종료(`SIGKILL`)된 경우에만 작업이 멈춘 채 남을 수 있으니, 그때는 `kill -CONT <PID>`로 직접 재개하세요. |
| **되돌릴 수 있는 감속** | THROTTLE은 nice 값 조정이 아니라 **멈췄다 재개하는 듀티사이클**입니다. 일반 사용자 권한으로는 nice를 낮췄다 되돌리지 못하는 경우가 많기 때문입니다. |
| **센서 실패 시 유지** | 온도를 못 읽으면 이전 단계를 유지합니다. |
| **비정상 값 무시** | −40 °C ~ 200 °C 밖의 값은 버립니다. |

> ⚠️ **면책**: 이 도구는 소프트웨어 기반의 보조 안전장치이며 하드웨어 보호를 보장하지 않습니다. 임계값은 자신의 CPU/GPU 제조사 권장 한도(예: Tjmax보다 충분히 낮게)에 맞춰 조정하고, 장시간 고부하 작업 전에는 **충분한 냉각과 전원 용량**을 먼저 확인하세요. `--apply`로 실제 시그널을 보내기 전에는 항상 `status`와 드라이런으로 타겟을 확인하세요.

---

## 🖥️ CLI 레퍼런스

```
python3 thermal_governor.py [--version] [-v] COMMAND ...
```

### `status` — 한 번 읽고 보고

```bash
python3 thermal_governor.py status
python3 thermal_governor.py status --json
python3 thermal_governor.py status --mock 'cpu=73;gpu=83' --name 'python*'
```

읽기 전용입니다. 센서가 하나도 없으면 종료 코드 `1`, 정상이면 `0`.

### `watch` — 감시 루프

```bash
python3 thermal_governor.py watch [--pid PID] [--name PATTERN] [--apply]
                                   [--interval 2.0] [--throttle-duty 0.5]
                                   [--max-ticks N] [--duration SEC] [--log FILE] [--json]
```

- 기본: `--interval 2.0`, 드라이런, 타겟 없음.
- `--apply`: 실제 제어 활성화.
- `--interval`: 폴링 주기(초).
- `--throttle-duty`: THROTTLE일 때 각 주기에서 타겟을 멈추는 비율 (0~1, 기본 0.5).
- `--log FILE`: 사람이 읽는 로그를 파일에 추가.
- `--json`: 틱마다 JSON 한 줄(모드·결정·이벤트·센서 오류).
- 종료 코드: `0` 정상, `1` 센서 없음/오류(감시 중 단 한 번도 유효한 온도를 읽지 못하고 종료한 경우 포함), `2` 사용법 오류.

### `simulate` — 하드웨어 없이 상태 기계 체험

```bash
python3 thermal_governor.py simulate --profile cpu-ramp
python3 thermal_governor.py simulate --profile gpu-ramp
python3 thermal_governor.py simulate --profile flap        # 히스테리시스 시연
python3 thermal_governor.py simulate --temps 60,80,90,88,74,71,60 --kind gpu
python3 thermal_governor.py simulate --profile cpu-ramp --json
```

내장 프로파일:

| 이름 | 내용 |
|---|---|
| `cpu-ramp` | 50 → 90 °C 상승 후 60 °C까지 냉각 (WARN→THROTTLE→PAUSE→재개) |
| `gpu-ramp` | 50 → 85 °C 상승 후 냉각 (GPU 임계값) |
| `flap` | 임계값 주변을 오르내려 WARN/THROTTLE 히스테리시스 확인 |
| `gpu-flap` | GPU용 동일 시나리오 |

---

## 🧪 테스트

```bash
python3 -m unittest discover -s tests -v
```

- **82개 테스트 ALL PASS** (Python 3.12에서 확인; 표준 라이브러리 `unittest`만 사용)
- 센서 파서(`nvidia-smi`, lm-sensors JSON, sysfs, LibreHardwareMonitor JSON), Mock 센서
- 정책 검증·승격/강등·히스테리시스·다중 센서·센서 실패 유지
- 보호 목록, 자기/조상 보호, 이름/PID 타겟 탐색
- 드라이런 시뮬레이션과 **실제 `sleep` 프로세스** 대상 `SIGSTOP`/`SIGCONT`·듀티사이클 감속·종료 복구
- CLI `status` / `watch` / `simulate`, JSON 출력, 오류 종료 코드

실제 시그널 테스트는 POSIX(Linux/macOS)에서만 실행되며 Windows에서는 자동으로 건너뜁니다.

---

## 🧱 기술 스택

- **Python 3.9+**, 표준 라이브러리만 사용 (`argparse`, `subprocess`, `signal`, `os`, `json`, `urllib`, `glob`)
- `psutil`은 **선택**: 있으면 Windows 프로세스 제어·프로세스 목록에 사용, 없으면 Linux `/proc` + `os.kill`로 동작
- 외부 서버·계정·API 키·텔레메트리 없음

### 프로젝트 구조

```
thermal-governor-ai/
├── thermal_governor.py            # 진입점 (python3 thermal_governor.py ...)
├── thermal_governor/
│   ├── __init__.py                # 버전
│   ├── __main__.py                # python3 -m thermal_governor
│   ├── sensors.py                 # 센서 추상화 + 백엔드 6종 + 파서
│   ├── governor.py                # 히스테리시스 상태 기계 (Policy/Governor/Decision)
│   ├── controller.py              # 타겟 탐색·보호 목록·pause/스로틀 펄스/재개
│   └── cli.py                     # status / watch / simulate
├── tests/
│   └── test_thermal_governor.py   # unittest 82개
├── LICENSE                        # MIT
├── .gitignore
└── README.md
```

---

## ⚠️ 알려진 한계

- **강제 종료(`SIGKILL`) 시 복구 불가**: 가디언이 `kill -9`로 죽으면 멈춘 작업은 `kill -CONT <PID>`로 직접 재개해야 합니다. `systemd`/작업 스케줄러로 운영할 때는 가디언에 `SIGTERM`을 주도록 설정하세요.
- **Windows는 `psutil` 필요**: 프로세스 suspend/resume에 `psutil`을 사용합니다. CPU 온도는 LibreHardwareMonitor 웹 서버(JSON)가 있어야 읽습니다.
- **GPU 메모리(V램) 온도·전력 제한**은 다루지 않습니다 — 온도만 봅니다.
- 컨테이너·VM 안에서는 호스트 센서가 보이지 않을 수 있습니다.
- 센서에 따라 GPU 이름이 `amdgpu`처럼 여러 값이 나올 수 있으며, 그중 최댓값을 사용합니다.

---

## 📄 라이선스

[MIT License](LICENSE) © 2026 thermal-governor-ai contributors

이슈·개선 제안·풀 리퀘스트 환영합니다. 새 센서 백엔드나 OS 지원을 추가할 때는 `sensors.py`에 `Sensor` 하위 클래스를 만들고 `tests/test_thermal_governor.py`에 파서 테스트를 함께 넣어 주세요.


---

## 🧰 More tools from @lasesed-hub

무의존성(MIT) AI 생산성 툴 시리즈입니다. 하나가 도움이 됐다면 다른 툴도 둘러보고 ⭐를 눌러 주세요 — 해외 사용자를 위해 모든 README는 영문 + 한국어입니다.

| Repo | What it does |
|---|---|
| [benefit-radar-kr](https://github.com/lasesed-hub/benefit-radar-kr) | Korean birthday perks, welfare programs & free contest deadlines in one PWA — [live demo](https://lasesed-hub.github.io/benefit-radar-kr/) |
| [multi-ai-hub](https://github.com/lasesed-hub/multi-ai-hub) | Quota, task log & prompt handoff hub for ChatGPT / Claude / Gemini / Ollama (CLI + local dashboard) |
| [handoff-at-14](https://github.com/lasesed-hub/handoff-at-14) | Writes a ready-to-paste `HANDOFF.md` when your AI budget hits 14% (Claude Code skill + CLI) |
| [ai-quota-queue](https://github.com/lasesed-hub/ai-quota-queue) | Auto-pause → sequential queue scheduler that stops parallel AI calls from burning quota |
| [thermal-governor-ai](https://github.com/lasesed-hub/thermal-governor-ai) **(this repo)** | CPU/GPU thermal guardian: warn → throttle → pause → auto-resume (dry-run by default) |
| [ps-agent-runner](https://github.com/lasesed-hub/ps-agent-runner) | Guarded PowerShell batch runner for isolated environments (dry-run by default) |
| [human-ai-desk](https://github.com/lasesed-hub/human-ai-desk) | Emergency input-lock killswitch + human desk ↔ AI workspace separation launcher & HUD |
| [hallu-guard-testbed](https://github.com/lasesed-hub/hallu-guard-testbed) | Hallucination taxonomy, zero-trust claim verifier, replay detection, rollback & freeze |
| [path-anchor-a](https://github.com/lasesed-hub/path-anchor-a) | Freezes project paths into `WORKSPACE_MAP.md` once so AI sessions stop hunting folders |

If one of these saves you time, a ⭐ on the repo helps others find it.
