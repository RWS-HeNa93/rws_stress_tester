from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil

from eventlog import (
    HardwareEvent,
    HardwareEventWatcher,
    EventLogUnavailable,
    latest_record_id,
    query_hardware_events,
)
from report_gen import build_stability_report
from routines import (
    ALL_CORES,
    AUTOMATIC,
    AUTOMATIC_TITLE,
    PER_CORE_MEMORY_BYTES,
    ROUTINES,
    RoutineSelection,
    RoutineStep,
    check_selection,
    describe_selection,
    find_routine,
    plan_steps,
    select_ycruncher_tests,
    test_names,
    ycruncher_stress_config,
)
from sysinfo import cpu_cores, detect_cpu_name, read_boot_time
from telemetry import (
    CPU_TEMP_LIMIT_C,
    GPU_TEMP_LIMIT_C,
    DEFAULT_TELEMETRY_MAPPINGS,
    TelemetryMonitor,
    TelemetrySample,
)


CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ERROR_PATTERN = re.compile(r'\b(error|failed|hardware failure|fatal|fault|corruption|mismatch)\b', re.IGNORECASE)

# y-cruncher reports failed stress rounds with lines like "Failed - Loss of Precision"
# and sometimes "Result: Failed" or "FAILED" in capitalised output.
YCRUNCHER_FAIL_PATTERN = re.compile(
    r'\b(failed\s*-|result\s*:\s*failed|hardware\s+error|compute\s+error|'  # failure verdicts
    r'illegal\s+instruction|segfault|signal\s+\d+|exception)\b',
    re.IGNORECASE,
)

# DiskSpd error indicators in its summary/output.
DISKSPD_ERROR_PATTERN = re.compile(
    r'\b(error\s+count|i/o\s+error|i/o failed|access\s+denied|invalid\s+handle)\b',
    re.IGNORECASE,
)

# Phrases that are NOT actual errors (log noise / informational lines).
ERROR_FALSE_POSITIVE = re.compile(
    r'(stop on error|error.handling|error.log|error.report|error.check|no errors|errors:\s*0|zero errors|error free)',
    re.IGNORECASE,
)

YCRUNCHER_TEST_KEYS = frozenset({"cpu", "ram", "psu"})
DISKSPD_TEST_KEYS = frozenset({"storage_read", "storage_write"})
FURMARK_TEST_KEYS = frozenset({"gpu", "vram", "psu"})

# FurMark's artifact scanner plugin reports corrupted frames as
# "*** Artifact found at position: [x ; y] - total artifacts: N - num frames scanned: M ***".
FURMARK_ARTIFACT_PATTERN = re.compile(r'\bartifact found\b', re.IGNORECASE)
# FurMark logs the GPU its OpenGL context runs on at startup, e.g. "GL_RENDERER: NVIDIA GeForce 940MX/PCIe/SSE2".
FURMARK_RENDERER_PATTERN = re.compile(r'GL_RENDERER:\s*(.+)')

# DiskSpd -L latency table row, e.g. "    max |    12.345 |       N/A |    12.345" (milliseconds).
DISKSPD_MAX_LATENCY_PATTERN = re.compile(r'^\s*max\s*\|(.*)$', re.IGNORECASE)
# A single I/O this slow means the drive or controller stalled (link resets, timeouts, failing media),
# even when no I/O error is reported. Far above what a healthy drive needs even at queue depth 128.
STORAGE_STALL_MS = 10_000.0

# RAM phase size: y-cruncher gets enough memory to bring the whole system to RAM_FILL_PERCENT of
# physical memory, worked out when the phase starts, but never so much that less than the safety
# margin stays free for Windows and this app (running out pages to disk and stalls or fails the test).
RAM_FILL_PERCENT = 90.0
RAM_FILL_PERCENT_RANGE = (10.0, 100.0)
RAM_SAFETY_MARGIN_GB = 2.0
RAM_SAFETY_MARGIN_MIN_GB = 0.5
RAM_TEST_MIN_GB = 1.0

# FurMark --furmark-vram-test-gb sizes (OpenGL demo only). The VRAM phase fills this much video
# memory with FurMark data while rendering, so faulty memory shows up as artifacts or a driver crash.
FURMARK_VRAM_TEST_SIZES_GB = (2, 4, 6, 8, 10, 12, 16, 20, 24, 32)
# Left free for the driver, the desktop and FurMark's own buffers. Data that does not fit spills
# into system RAM over PCIe, which then gets tested instead of the VRAM.
VRAM_HEADROOM_GB = 1.0

# DiskSpd test file: large enough to get past SSD DRAM/SLC caches, bounded by free space.
DISKSPD_MAX_FILE_GIB = 8
DISKSPD_FREE_SPACE_FRACTION = 0.2

# A failing engine can print an error on every line; list the first few per phase, count the rest.
MAX_ENGINE_ERRORS_LISTED = 10

THERMAL_ABORT_MESSAGE = "Thermal Failure - Aborted"
CRASH_STATUS = "FAILED (System Crash)"
STDERR_PREFIX = "[STDERR] "
# Log lines for things worth checking that do not fail the test, shown in yellow.
WARNING_NOTE_PREFIX = "[APP] WARNING: "

# A phase made of several y-cruncher runs (chosen routines, core cycling):
# - y-cruncher prints some hundred lines about the machine before every run; the phase log keeps
#   them for the first run only, and for the others starts where the test itself does.
YCRUNCHER_RUN_START = "Allocating Memory"
# - y-cruncher counts its time limit from the moment it starts testing, which is after it has
#   allocated its memory (seconds for a few GB, a minute for a large RAM test) and printed this.
#   A run's time is counted from there too, so it finishes its last test instead of being stopped
#   in the middle of it; the runs after it start that much later and are shortened to fit.
YCRUNCHER_TEST_START = "Iteration: 0"
# - y-cruncher's launcher exits with code 0 whatever happens: after a wrong result (which it
#   reports in lines the app flags) and also when the binary doing the work crashes or is killed,
#   which can leave nothing but the shell's "Killed" in the output. What every run that got to its
#   end prints, pass or fail, is this line; a run that exits without it did not finish. Turns of a
#   few seconds leave no room for judging that by how early the run ended.
YCRUNCHER_RUN_END = "Test Finished"
# - How long to wait for the last output of a run that has exited, before judging it.
RUN_OUTPUT_WAIT_SECONDS = 2.0
# - A run is never planned shorter than this, however late the runs before it finished.
STEP_MIN_SECONDS = 5
# - The summary of a phase names this many commands; the phase log has them all.
MAX_COMMANDS_LISTED = 3
# Engines finish on their own slightly after the phase deadline (startup time, DiskSpd warmup,
# final summaries). Give them this long to exit cleanly before they are killed.
PROCESS_EXIT_GRACE_SECONDS = 60
# Per-engine override; a phase waits for the longest of its engines.
# - DiskSpd prints its whole result summary (including error counts) only at the end, after a 5 s warm-up.
# - FurMark's --max-time starts counting after its own startup, so it exits a few seconds late.
# - y-cruncher does not stop at -TL (it starts another test), so waiting longer only adds unplanned load.
ENGINE_EXIT_GRACE_SECONDS = {
    "diskspd.exe": 120,  # also covers creating the multi-GB test file on slow drives
    "furmark.exe": 30,
    "y-cruncher.exe": 10,
}
# An engine that exits this many seconds before the phase deadline did not run the full test.
PREMATURE_EXIT_TOLERANCE_SECONDS = 5
# How often a phase looks whether its engines have exited (the dashboard is updated once a second).
ENGINE_POLL_SECONDS = 0.25
# How long the log writer keeps draining engine output after the phase has been stopped.
MONITOR_DRAIN_SECONDS = 5.0
PROCESS_KILL_WAIT_SECONDS = 5.0

RUN_ID_PATTERN = re.compile(r"^\d{8}_\d{6}$")
# Windows works out its boot time from the clock and the time since boot, so the same boot can
# read a few seconds apart (more after the clock is synchronised). A restart moves it further.
BOOT_TIME_TOLERANCE_SECONDS = 120

# Windows status codes a process ends with when it crashes or is killed, rather than reporting
# a failed test itself. Exit codes are shown as negative numbers or huge unsigned ones otherwise.
WINDOWS_EXIT_CODES = {
    0xC0000005: "access violation - the program crashed reading or writing invalid memory",
    0xC0000006: "in-page error - the program could not be read from disk (failing drive or USB stick?)",
    0xC000001D: "illegal instruction - the CPU ran an instruction it does not support, or the CPU is unstable",
    0xC0000094: "integer divide by zero",
    0xC0000096: "privileged instruction",
    0xC00000FD: "stack overflow",
    0xC0000135: "a required DLL was not found",
    0xC0000139: "a DLL function was not found (DLL version mismatch)",
    0xC0000142: "a DLL failed to initialize",
    0xC000013A: "terminated by Ctrl+C or console close",
    0xC0000374: "heap corruption",
    0xC0000409: "the program aborted itself after detecting memory corruption (fail-fast)",
    0xC0000417: "invalid parameter passed to the C runtime",
    0xC0000420: "assertion failure",
    0x80000003: "breakpoint - the program stopped itself deliberately",
}


def describe_exit_code(rc: int | None) -> str:
    """Readable form of a process exit code, e.g. '0xC0000005 (access violation - ...)'."""
    if rc is None:
        return "none (still running when stopped)"
    unsigned = rc & 0xFFFFFFFF
    if unsigned in WINDOWS_EXIT_CODES:
        return f"0x{unsigned:08X} ({WINDOWS_EXIT_CODES[unsigned]})"
    if unsigned >= 0xC0000000:
        return f"0x{unsigned:08X} (crashed with an unrecognized Windows error)"
    if rc == 0:
        return "0 (success)"
    return f"{rc} (error code reported by the engine)"

EVENT_LOG = "log"
EVENT_STATUS = "status"
EVENT_TELEMETRY = "telemetry"
EVENT_PHASE = "phase"
EVENT_FINISHED = "finished"
EVENT_ABORTED = "aborted"
EVENT_ALERT = "alert"
EVENT_WARNING = "warning"
EVENT_PHASE_LOGS = "phase_logs"


def is_error_line(line: str, test_key: str) -> bool:
    """Determine whether a stdout/stderr line represents a genuine error.

    Uses a layered approach:
    1. Reject known false-positive phrases first.
    2. Apply engine-specific patterns for the active test.
    3. Fall back to the generic ERROR_PATTERN.
    """
    lowered = line.lower().strip()
    if not lowered:
        return False

    if ERROR_FALSE_POSITIVE.search(lowered):
        return False

    if test_key in YCRUNCHER_TEST_KEYS and YCRUNCHER_FAIL_PATTERN.search(lowered):
        return True
    if test_key in DISKSPD_TEST_KEYS and DISKSPD_ERROR_PATTERN.search(lowered):
        return True
    if test_key in DISKSPD_TEST_KEYS and _is_storage_stall(lowered):
        return True
    if test_key in FURMARK_TEST_KEYS and FURMARK_ARTIFACT_PATTERN.search(lowered):
        return True

    return bool(ERROR_PATTERN.search(lowered))


def ram_test_size_gb(fill_percent: float, safety_margin_gb: float) -> float:
    """Memory for y-cruncher so the system reaches fill_percent in use, leaving safety_margin_gb free."""
    memory = psutil.virtual_memory()
    gib = 1024 ** 3
    total_gb = memory.total / gib
    in_use_gb = (memory.total - memory.available) / gib
    return max(0.0, min(total_gb * fill_percent / 100 - in_use_gb, total_gb - in_use_gb - safety_margin_gb))


def _is_storage_stall(line: str) -> bool:
    match = DISKSPD_MAX_LATENCY_PATTERN.match(line)
    if not match:
        return False
    for cell in match.group(1).split("|"):
        try:
            if float(cell.strip()) >= STORAGE_STALL_MS:
                return True
        except ValueError:
            continue
    return False


def format_seconds(seconds: float) -> str:
    """A planned time in words: "5 min", "50 s", "1 min 30 s"."""
    minutes, rest = divmod(int(round(seconds)), 60)
    if minutes and rest:
        return f"{minutes} min {rest} s"
    return f"{minutes} min" if minutes else f"{rest} s"


def planned_run_seconds(step: RoutineStep, first: bool, window_left: float) -> int:
    """How long a run of a phase is asked to take when it starts, `window_left` seconds before the
    end of its window on the phase's clock.

    The first run gets its planned time. A later one gets what is left of its window, so that a
    phase whose runs finish a little late still ends on time; never more than planned (time a run
    before it did not use is not its own), and never less than STEP_MIN_SECONDS. A run whose time
    the operator set (a core's turn) always gets that time: the phase ends later instead.
    """
    if first or step.fixed:
        return step.seconds
    return max(min(step.seconds, int(round(window_left))), min(step.seconds, STEP_MIN_SECONDS))


def engine_name(command: list[str] | str) -> str:
    """Executable name of an engine command ("y-cruncher.exe", "furmark.exe", "diskspd.exe")."""
    executable = command[0] if isinstance(command, list) else str(command).split(" ", 1)[0]
    return Path(executable).name


def recommended_vram_test_gb(detected_gb: float | None) -> int:
    """Largest FurMark VRAM test size that leaves VRAM_HEADROOM_GB free (the smallest size if unknown)."""
    if not detected_gb:
        return FURMARK_VRAM_TEST_SIZES_GB[0]
    fitting = [size for size in FURMARK_VRAM_TEST_SIZES_GB if size <= detected_gb - VRAM_HEADROOM_GB]
    return fitting[-1] if fitting else FURMARK_VRAM_TEST_SIZES_GB[0]


@dataclass
class TestDefinition:
    key: str
    label: str
    duration_minutes: int
    ram_fill_percent: float = RAM_FILL_PERCENT
    ram_safety_margin_gb: float = RAM_SAFETY_MARGIN_GB
    ram_gb: float = 0.0  # worked out when the RAM phase starts
    target_drive: str = ""
    gpu_resolution: str = "1280x720"
    vram_gb: int = 0
    # CPU and RAM: the routines the operator chose, each with its time; empty = the automatic schedule.
    routines: tuple[RoutineSelection, ...] = ()


@dataclass
class EngineOutput:
    """Which engine run an output line came from, for the one thread that writes the phase log."""

    step_index: int | None = None  # the run's place in a phase made of several
    label: str = ""  # added to the issues its lines raise
    skip_banner: bool = False  # leave out y-cruncher's start-up text, up to YCRUNCHER_RUN_START
    testing_since: float | None = None  # when y-cruncher started testing (YCRUNCHER_TEST_START), monotonic
    finished: bool = False  # y-cruncher got to the end of its run (YCRUNCHER_RUN_END)


@dataclass
class PhaseRun:
    """What a running phase carries from one engine run to the next."""

    test: TestDefinition
    app_log_path: Path
    native_log_path: Path | None = None
    steps: list[RoutineStep] = field(default_factory=list)  # y-cruncher runs of a CPU or RAM phase
    steps_started: int = 0
    # Reported run by run: each run is announced, its issues carry its name (and core), and the log
    # ends with the routines' results. So for chosen routines, and for an automatic CPU phase that
    # cycles the cores; not for the single run of any other automatic phase.
    by_run: bool = False
    commands: list[list[str]] = field(default_factory=list)
    exit_codes: list[int | None] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # written to the end of the phase log
    # Engine output and notes on their way to the log writer, and its bookkeeping.
    lines: queue.Queue[tuple[str, str, EngineOutput | None] | None] = field(default_factory=queue.Queue)
    done: threading.Event = field(default_factory=threading.Event)
    streams_attached: int = 0
    streams_closed: int = 0


@dataclass
class SessionSummary:
    completed_at: datetime
    tests: list[dict[str, Any]]
    max_cpu_temp: float
    max_gpu_temp: float
    max_ram_load: float
    max_cpu_power: float
    max_gpu_power: float
    max_total_power: float
    issues: list[str]
    clean_run: bool
    verdict: str
    report_path: str = ""
    report_error: str = ""
    run_id: str = ""
    started_at: str = ""
    machine_name: str = ""
    event_log_monitored: bool = False
    # Windows event log findings worth checking; they do not affect the verdict or the certificate.
    warnings: list[str] = field(default_factory=list)


class StressOrchestrator:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.engines_root = root / "Engines"
        self.state_path = root / "test_state.json"
        self.settings_path = root / "settings.json"
        self.presets_path = root / "presets.json"
        self.report_dir = root / "reports"
        self.event_queue: queue.Queue[dict[str, Any]] = queue.Queue()

        self.telemetry = TelemetryMonitor(self.engines_root)
        self.stop_event = threading.Event()
        self.telemetry_stop_event = threading.Event()
        self.session_active_event = threading.Event()
        self.session_thread: threading.Thread | None = None
        self.telemetry_thread: threading.Thread | None = None
        self.engine_monitor_thread: threading.Thread | None = None
        self.active_processes: list[subprocess.Popen[str]] = []
        self.active_test_key: str | None = None
        self.active_phase_index = 0
        self.planned_tests: list[TestDefinition] = []
        self.test_results: list[dict[str, Any]] = []
        self.issues: list[str] = []           # session-wide issues (crash recovery, telemetry, etc)
        self._phase_issues: list[str] = []    # per-test issues, reset before each phase
        self.warnings: list[str] = []         # worth checking, never fail a test
        self._phase_warnings: list[str] = []
        self._phase_engine_errors = 0         # error lines engines printed this phase, listed or not
        self._phase_failed_steps: set[int] = set()  # runs of a stepped phase that raised an issue
        self._phase_activity = ""             # what the phase is running right now, for the dashboard
        self.max_cpu_temp = 0.0
        self.max_gpu_temp = 0.0
        self.max_ram_load = 0.0
        self.max_cpu_power = 0.0
        self.max_gpu_power = 0.0
        self.max_total_power = 0.0
        self._phase_max: dict[str, float] = self._empty_phase_max()
        self.manual_abort = False
        self._monitor_lock = threading.Lock()
        # Guards issue lists and telemetry maxima, which are written by the telemetry,
        # engine-monitor and session threads concurrently.
        self._state_lock = threading.RLock()
        self.cpu_temp_limit_c = CPU_TEMP_LIMIT_C
        self.gpu_temp_limit_c = GPU_TEMP_LIMIT_C
        self.cpu_name = detect_cpu_name()
        self._phase_gpu_name = ""  # GPU FurMark renders on in the current phase, once its log reports it
        # Readings the loaded settings.json had no entry for, i.e. added since the assignment was saved.
        self.new_telemetry_readings: list[str] = []

        self.run_id = ""
        self.run_dir: Path | None = None
        self.logs_dir: Path | None = None
        self.started_at: datetime | None = None
        self.generate_report = True
        # Windows event log watching: each phase picks up after the last event the previous phase read,
        # so every event is reported once per session.
        self._event_record_id: int | None = None
        self.report_event_log_warnings = True
        self._event_log_unavailable_reported = False

    def load_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            return default

    def save_json(self, path: Path, payload: Any) -> None:
        # Write-then-rename with fsync so a hard power-off (the PSU test's failure mode)
        # never leaves a truncated settings or crash-state file behind.
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.tmp")
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, default=str))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)

    @staticmethod
    def _normalize_temperature_limit(value: Any, default: float) -> float:
        # The hardcoded limits are hard ceilings: settings may lower the kill switch, never raise it.
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(parsed) or parsed <= 0:
            return default
        return min(parsed, default)

    def load_settings(self) -> dict[str, Any]:
        defaults = {
            "logo_path": "",
            "include_customer_name": False,
            "customer_name": "",
            "include_machine_name": False,
            "certificate_machine_name": "",
            "telemetry_mappings": DEFAULT_TELEMETRY_MAPPINGS.copy(),
            "sensor_assignment_confirmed": False,
            "sensors_reviewed_with_pawnio": True,
            "cpu_temp_limit_c": CPU_TEMP_LIMIT_C,
            "gpu_temp_limit_c": GPU_TEMP_LIMIT_C,
            "event_log_warnings": True,
            "ui_theme": "",  # empty = the UI's default skin
            # Interface scale, a factor on top of Windows' display scaling (which Qt follows); 0 = none.
            "ui_scaling": 0.0,
        }
        loaded = self.load_json(self.settings_path, defaults)
        if not isinstance(loaded, dict):
            return defaults

        settings = defaults.copy()
        settings["logo_path"] = str(loaded.get("logo_path", "") or "")
        settings["include_customer_name"] = bool(loaded.get("include_customer_name", False))
        settings["customer_name"] = str(loaded.get("customer_name", "") or "")
        settings["include_machine_name"] = bool(loaded.get("include_machine_name", False))
        settings["certificate_machine_name"] = str(loaded.get("certificate_machine_name", "") or "")
        settings["cpu_temp_limit_c"] = self._normalize_temperature_limit(loaded.get("cpu_temp_limit_c"), CPU_TEMP_LIMIT_C)
        settings["gpu_temp_limit_c"] = self._normalize_temperature_limit(loaded.get("gpu_temp_limit_c"), GPU_TEMP_LIMIT_C)
        settings["event_log_warnings"] = bool(loaded.get("event_log_warnings", True))
        settings["ui_theme"] = str(loaded.get("ui_theme", "") or "")
        try:
            scaling = float(loaded.get("ui_scaling", 0.0) or 0.0)
        except (TypeError, ValueError):
            scaling = 0.0
        settings["ui_scaling"] = scaling if math.isfinite(scaling) and 0.5 <= scaling <= 4.0 else 0.0

        mappings = loaded.get("telemetry_mappings")
        if isinstance(mappings, dict):
            self.new_telemetry_readings = [key for key in DEFAULT_TELEMETRY_MAPPINGS if key not in mappings]
            normalized_mappings = DEFAULT_TELEMETRY_MAPPINGS.copy()
            for key in normalized_mappings:
                value = mappings.get(key)
                normalized_mappings[key] = str(value).strip() if value else None
            settings["telemetry_mappings"] = normalized_mappings

        if "sensor_assignment_confirmed" in loaded:
            settings["sensor_assignment_confirmed"] = bool(loaded.get("sensor_assignment_confirmed"))
        else:
            # Settings from before the first-run review: a machine with sensors assigned was set up by hand.
            settings["sensor_assignment_confirmed"] = any(settings["telemetry_mappings"].values())
        settings["sensors_reviewed_with_pawnio"] = bool(loaded.get("sensors_reviewed_with_pawnio", True))

        return settings

    def save_settings(self, settings: dict[str, Any]) -> None:
        self.save_json(self.settings_path, settings)

    def load_presets(self) -> dict[str, Any]:
        loaded = self.load_json(self.presets_path, {})
        if not isinstance(loaded, dict):
            return {}
        return {str(name): payload for name, payload in loaded.items() if isinstance(payload, dict)}

    def save_presets(self, presets: dict[str, Any]) -> None:
        self.save_json(self.presets_path, presets)

    def configure_telemetry(self, mappings: dict[str, Any] | None) -> dict[str, str | None]:
        return self.telemetry.set_sensor_mappings(mappings)

    def configure_thermal_limits(self, settings: dict[str, Any] | None) -> dict[str, float]:
        if isinstance(settings, dict):
            cpu_limit = self._normalize_temperature_limit(settings.get("cpu_temp_limit_c"), CPU_TEMP_LIMIT_C)
            gpu_limit = self._normalize_temperature_limit(settings.get("gpu_temp_limit_c"), GPU_TEMP_LIMIT_C)
        else:
            cpu_limit = CPU_TEMP_LIMIT_C
            gpu_limit = GPU_TEMP_LIMIT_C

        self.cpu_temp_limit_c = cpu_limit
        self.gpu_temp_limit_c = gpu_limit
        return {
            "cpu_temp_limit_c": cpu_limit,
            "gpu_temp_limit_c": gpu_limit,
        }

    def list_telemetry_sensors(self) -> list[dict[str, Any]]:
        return [
            {
                "sensor_id": sensor.sensor_id,
                "sensor_name": sensor.sensor_name,
                "sensor_type": sensor.sensor_type,
                "hardware_name": sensor.hardware_name,
                "hardware_type": sensor.hardware_type,
                "hardware_role": sensor.hardware_role,
                "display_name": sensor.display_name,
                "value": sensor.value,
            }
            for sensor in self.telemetry.list_available_sensors()
        ]

    def get_pawnio_status(self) -> dict[str, Any]:
        return self.telemetry.get_pawnio_status()

    def reload_telemetry(self) -> None:
        """Rebuild the sensor session, e.g. so a freshly installed PawnIO driver is used."""
        self.telemetry.reopen()

    def check_crash_recovery(self, report_warnings: bool = True) -> dict[str, Any] | None:
        if not self.state_path.exists():
            return None
        payload = self.load_json(self.state_path, None)
        if isinstance(payload, dict) and payload.get("status") != "running":
            self.clear_state_file()
            return None
        if not isinstance(payload, dict):
            # The state file is only ever left behind by an interrupted run; an unreadable one
            # means the machine went down while it was being written.
            payload = {"status": "running", "current_test": "", "run_id": ""}

        failures, warnings = self._crash_windows_events(payload)
        payload["system_restarted"] = self._crash_restarted(payload)
        payload["windows_events"] = failures
        payload["windows_warnings"] = warnings if report_warnings else []
        payload["summary_path"] = self._reconstruct_crashed_run(payload)
        self.clear_state_file()
        return payload

    @staticmethod
    def _crash_restarted(state: dict[str, Any]) -> bool | None:
        """True when Windows restarted since the phase began, False when only the app went away,
        None when unknown (state files from before boot times were recorded)."""
        recorded = state.get("boot_time")
        current = read_boot_time()
        if not isinstance(recorded, (int, float)) or isinstance(recorded, bool) or not recorded or not current:
            return None
        return abs(current - float(recorded)) > BOOT_TIME_TOLERANCE_SECONDS

    @staticmethod
    def _crash_windows_events(state: dict[str, Any]) -> tuple[list[str], list[str]]:
        """What Windows logged since the crashed phase started, as (failures, warnings worth checking):
        blue screens, power loss and uncorrected hardware errors first, then milder events."""
        record_id = state.get("event_record_id")
        if not isinstance(record_id, int) or isinstance(record_id, bool):
            return [], []
        try:
            events = query_hardware_events(record_id, include_after_restart=True).events
        except EventLogUnavailable:
            return [], []
        gpu_under_load = str(state.get("current_test", "") or "") in FURMARK_TEST_KEYS
        failures: list[str] = []
        warnings: list[str] = []
        for event in events:
            failure = event.is_failure(gpu_under_load)
            (failures if failure else warnings).append(event.describe(failure))
        return failures, warnings

    def _reconstruct_crashed_run(self, state: dict[str, Any]) -> str:
        run_id = str(state.get("run_id", "") or "")
        if not RUN_ID_PATTERN.match(run_id):
            return ""
        run_dir = self.root / "results" / run_id
        logs_dir = run_dir / "logs"
        if not logs_dir.is_dir():
            return ""

        test_key = str(state.get("current_test", "") or "")
        label = self._test_catalog().get(test_key, test_key or "Unknown test")
        step = str(state.get("current_step", "") or "")
        during = f"{label} ({step})" if step else label
        if state.get("system_restarted") is False:
            crash_note = (
                f"The app stopped unexpectedly during {during} while the system kept running (it was killed, "
                "crashed, or the user signed out). Run summary reconstructed on next application launch."
            )
        else:
            crash_note = f"System crash detected during {during}. Run summary reconstructed on next application launch."

        completed = self.load_json(logs_dir / "engine_meta.json", [])
        tests = [
            {
                "test_name": entry.get("test_name", ""),
                "engine_name": entry.get("engine_name", ""),
                "status": entry.get("status", ""),
                "duration_seconds": entry.get("duration_seconds", 0),
                "command_line": entry.get("command_line", ""),
                "log_file_path": entry.get("log_file_path", ""),
                "native_engine_log_file_path": entry.get("native_engine_log_file_path"),
                "selected_ram_gb": entry.get("selected_ram_gb", 0.0),
                "selected_vram_gb": entry.get("selected_vram_gb", 0),
                "selected_routines": entry.get("selected_routines", ""),
            }
            for entry in (completed if isinstance(completed, list) else [])
            if isinstance(entry, dict)
        ]
        crashed_log = logs_dir / f"{test_key}_stdout.log" if test_key else None
        tests.append(
            {
                "test_name": label,
                "engine_name": "",
                "status": CRASH_STATUS,
                "duration_seconds": 0,
                "command_line": "",
                "log_file_path": str(crashed_log) if crashed_log else "",
                "native_engine_log_file_path": None,
                "selected_ram_gb": 0.0,
            }
        )

        windows_events = [str(line) for line in state.get("windows_events") or []]
        windows_warnings = [str(line) for line in state.get("windows_warnings") or []]
        if crashed_log is not None:
            try:
                with open(crashed_log, "a", encoding="utf-8") as handle:
                    handle.write(f"[APP] {crash_note}\n")
                    for line in windows_events:
                        handle.write(f"[APP] {line}\n")
                    for line in windows_warnings:
                        handle.write(f"{WARNING_NOTE_PREFIX}{line}\n")
            except OSError:
                pass

        summary_path = run_dir / "run_summary.json"
        try:
            self.save_json(
                summary_path,
                {
                    "run_id": run_id,
                    "machine_name": socket.gethostname(),
                    "started_at": "",
                    "completed_at": datetime.now().isoformat(),
                    "final_verdict": "UNSTABLE",
                    "verdict": "UNSTABLE",
                    "clean_run": False,
                    "crash_recovered": True,
                    "issues": [crash_note, *windows_events],
                    "warnings": windows_warnings,
                    "tests": tests,
                },
            )
        except OSError:
            return ""
        return str(summary_path)

    def clear_state_file(self) -> None:
        try:
            self.state_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def start_session(
        self,
        selections: dict[str, int],
        settings: dict[str, Any],
        ram_fill_percent: float = RAM_FILL_PERCENT,
        ram_safety_margin_gb: float = RAM_SAFETY_MARGIN_GB,
        target_drive: str = "",
        gpu_resolution: str = "1280x720",
        generate_report: bool = True,
        vram_gb: int = 0,
        routines: dict[str, list[RoutineSelection]] | None = None,
    ) -> None:
        """`routines` holds, for a CPU or RAM phase, the routines chosen for it and their times (the
        phase then lasts as long as they add up to); a phase not in it runs the automatic schedule."""
        if self.session_thread and self.session_thread.is_alive():
            raise RuntimeError("A diagnostics session is already running.")

        planned_tests = self._build_plan(selections, ram_fill_percent, ram_safety_margin_gb, target_drive, gpu_resolution, vram_gb, routines)

        self.configure_telemetry(settings.get("telemetry_mappings"))
        self.configure_thermal_limits(settings)

        self.run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.run_dir = self.root / "results" / self.run_id
        self.logs_dir = self.run_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.started_at = datetime.now()
        self.report_event_log_warnings = bool(settings.get("event_log_warnings", True))
        self._event_log_unavailable_reported = False
        try:
            self._event_record_id = latest_record_id()
        except EventLogUnavailable:
            self._event_record_id = None  # the first phase tries again and reports it

        self.stop_event.clear()
        self.manual_abort = False
        with self._state_lock:
            self.issues = []
            self._phase_issues = []
            self.warnings = []
            self._phase_warnings = []
            self.max_cpu_temp = 0.0
            self.max_gpu_temp = 0.0
            self.max_ram_load = 0.0
            self.max_cpu_power = 0.0
            self.max_gpu_power = 0.0
            self.max_total_power = 0.0
            self._phase_max = self._empty_phase_max()
        self.test_results = []
        self.active_test_key = None
        self.generate_report = generate_report
        self.planned_tests = planned_tests
        self.session_active_event.set()
        self._ensure_telemetry_thread()

        self.session_thread = threading.Thread(
            target=self._run_session,
            args=(settings,),
            name="session-orchestrator",
            daemon=True,
        )
        self.session_thread.start()

    def abort_session(self) -> None:
        if not (self.session_thread and self.session_thread.is_alive()):
            return
        self.manual_abort = True
        self.stop_event.set()
        self.session_active_event.clear()
        self._emit(EVENT_STATUS, message="Abort requested")
        self._stop_active_processes()

    def is_session_running(self) -> bool:
        return bool(self.session_thread and self.session_thread.is_alive())

    def shutdown(self) -> None:
        self.abort_session()
        if self.session_thread and self.session_thread.is_alive():
            # Let the session thread flush logs and clear the crash-state file.
            self.session_thread.join(timeout=PROCESS_KILL_WAIT_SECONDS + MONITOR_DRAIN_SECONDS + 2)
        self.telemetry_stop_event.set()
        if self.telemetry_thread and self.telemetry_thread.is_alive():
            self.telemetry_thread.join(timeout=2.5)
        self.telemetry.close()

    def _run_session(self, settings: dict[str, Any]) -> None:
        summary: SessionSummary | None = None
        try:
            total = len(self.planned_tests)
            for index, test in enumerate(self.planned_tests, start=1):
                if self.stop_event.is_set():
                    break
                self.active_test_key = test.key
                self.active_phase_index = index
                upcoming_seconds = sum(t.duration_minutes * 60 for t in self.planned_tests[index:])
                self._emit(
                    EVENT_PHASE,
                    phase_index=index,
                    total_phases=total,
                    label=test.label,
                    duration_minutes=test.duration_minutes,
                    remaining_seconds=test.duration_minutes * 60,
                    total_remaining_seconds=test.duration_minutes * 60 + upcoming_seconds,
                    tested_hardware=self._tested_hardware(test),
                )
                result = self._run_test(test)
                self.test_results.append(result)

                if result["status"] in ("ABORTED", "THERMAL_ABORT"):
                    break
        except Exception as exc:
            if not self.manual_abort:
                self._record_issue(f"Session error: {exc}", phase=False)
                self._emit(EVENT_ALERT, message=f"Session error: {exc}")
        finally:
            self.session_active_event.clear()
            self.stop_event.set()
            self._stop_active_processes()
            try:
                summary = self._finalize_session(settings, aborted=self.manual_abort)
            except Exception as exc:
                self._emit(EVENT_ALERT, message=f"Unable to write run summary: {exc}")
            self.clear_state_file()
            # Always emit a terminal event, otherwise the dashboard stays locked in "running".
            if self.manual_abort:
                self._emit(EVENT_ABORTED, message="Diagnostics session aborted. No report generated.")
            elif summary is not None:
                self._emit(EVENT_FINISHED, summary=asdict(summary))
            else:
                self._emit(EVENT_ABORTED, message="Diagnostics session ended unexpectedly. See the console for details.")

    def _run_test(self, test: TestDefinition) -> dict[str, Any]:
        status = "PASSED"
        with self._state_lock:
            self._phase_issues = []  # reset per-test issues — do NOT inherit from prior phases
            self._phase_warnings = []
            self._phase_engine_errors = 0
            self._phase_failed_steps = set()
            self._phase_max = self._empty_phase_max()
        self._phase_gpu_name = ""
        self._phase_activity = ""
        test_started_at = datetime.now()
        self._write_state_file(test.key, test_started_at)

        run = PhaseRun(
            test=test,
            app_log_path=self.logs_dir / f"{test.key}_stdout.log",
            native_log_path=self.logs_dir / f"{test.key}_ycruncher.log" if test.key in YCRUNCHER_TEST_KEYS else None,
        )
        app_log_path = run.app_log_path
        native_log_path = run.native_log_path
        commands = run.commands
        app_notes = run.notes
        self.engine_monitor_thread = None
        event_watcher: HardwareEventWatcher | None = None

        try:
            # A CPU or RAM phase is one or more y-cruncher runs; every other phase one run of its engines.
            run.steps = self._phase_steps(test)
            run.by_run = bool(test.routines) or len(run.steps) > 1
            event_watcher = self._start_event_watcher(test, app_notes)

            # Start our background thread to drain logs and write to file
            self.engine_monitor_thread = threading.Thread(
                target=self._monitor_process_output,
                args=(run,),
                name="engine-monitor",
                daemon=True,
            )
            self.engine_monitor_thread.start()

            # Each run has a window on the phase's clock. A run that starts late is shortened to end
            # with its window, so the phase ends on time (see planned_run_seconds). After a run that
            # stopped early (it failed) the following windows move up; after one whose time the
            # operator set, which is never shortened, they start where it ended.
            window_start = time.monotonic()
            for index in range(max(1, len(run.steps))):
                if self.stop_event.is_set():
                    break
                planned = run.steps[index].seconds if run.steps else test.duration_minutes * 60
                window_end = window_start + planned
                ended_early = self._run_engines(run, index, window_end, started_at=test_started_at)
                fixed = bool(run.steps) and run.steps[index].fixed
                window_start = time.monotonic() if ended_early or fixed else window_end

            if event_watcher is not None:
                self._stop_event_watcher(event_watcher)
                if event_watcher.suppressed_failures and not self.manual_abort:
                    self._flag_phase_issue(
                        f"{test.label}: Windows logged {event_watcher.suppressed_failures} more hardware error(s) "
                        "or driver reset(s) not listed here; see Event Viewer > Windows Logs > System.",
                        app_notes,
                    )
                if event_watcher.suppressed_warnings and not self.manual_abort:
                    self._flag_phase_warning(
                        f"{test.label}: Windows logged {event_watcher.suppressed_warnings} more event(s) worth "
                        "checking not listed here; see Event Viewer > Windows Logs > System.",
                        app_notes,
                    )
                event_watcher = None

            # ---- Determine status from per-test issues ONLY ----
            with self._state_lock:
                phase_issues = self._phase_issues[:]
            if self.manual_abort:
                status = "ABORTED"
            elif THERMAL_ABORT_MESSAGE in phase_issues:
                status = "THERMAL_ABORT"
            elif self.stop_event.is_set():
                # Stopped by a safety mechanism other than the thermal switch (e.g. telemetry loss).
                status = "ABORTED"
            elif phase_issues:
                status = "FAILED"

        except Exception as exc:
            status = "ABORTED" if self.manual_abort else "FAILED"
            if not self.manual_abort:
                self._flag_phase_issue(f"{test.label} could not run: {exc}", app_notes)

        finally:
            self._stop_active_processes()
            self._phase_activity = ""
            if event_watcher is not None:
                self._stop_event_watcher(event_watcher)
            with self._state_lock:
                if THERMAL_ABORT_MESSAGE in self._phase_issues:
                    app_notes.append(THERMAL_ABORT_MESSAGE)
            if self.engine_monitor_thread is not None:
                for note in app_notes:
                    run.lines.put(("note", note, None))
                run.done.set()
                self.engine_monitor_thread.join(timeout=MONITOR_DRAIN_SECONDS + 2.0)
            else:
                self._append_notes_to_log(app_log_path, app_notes)
            if test.key in DISKSPD_TEST_KEYS:
                self._cleanup_diskspd_target(test.target_drive)
            self.clear_state_file()

        # Counted once the output monitor has finished, so every engine line is included.
        with self._state_lock:
            unlisted_engine_errors = self._phase_engine_errors - MAX_ENGINE_ERRORS_LISTED
        if unlisted_engine_errors > 0 and not self.manual_abort:
            engine_notes: list[str] = []
            self._flag_phase_issue(
                f"{test.label}: the engine output had {unlisted_engine_errors} more error line(s) not listed here; "
                "see the phase log.",
                engine_notes,
            )
            self._append_notes_to_log(app_log_path, engine_notes)
            if status == "PASSED":
                status = "FAILED"

        # Likewise once every engine line has been read: which routines, and which cores, had errors.
        routine_results = self._routine_results(run)
        if run.by_run and run.steps_started and not self.manual_abort:
            result_notes = [f"[APP] {line}" for line in self._routine_result_lines(routine_results)]
            failed_cores = sorted({label for result in routine_results for label in result["failed_cores"]})
            if failed_cores:
                self._flag_phase_issue(
                    f"{test.label}: errors while a single core was under load, on {', '.join(failed_cores)}.",
                    result_notes,
                )
                if status == "PASSED":
                    status = "FAILED"
            self._append_notes_to_log(app_log_path, result_notes)

        if test.key in FURMARK_TEST_KEYS and commands:
            furmark_log_path, artifact_lines = self._collect_furmark_log(test.key, test_started_at)
            if test.key in ("gpu", "vram") and furmark_log_path is not None:
                native_log_path = furmark_log_path
            with self._state_lock:
                already_flagged = any(FURMARK_ARTIFACT_PATTERN.search(issue) for issue in self._phase_issues)
            if artifact_lines and not already_flagged and not self.manual_abort:
                late_notes: list[str] = []
                self._flag_phase_issue(
                    f"{test.label}: FurMark artifact scanner reported rendering errors "
                    f"({len(artifact_lines)} report(s)): {artifact_lines[-1]}",
                    late_notes,
                )
                self._append_notes_to_log(app_log_path, late_notes)
                if status == "PASSED":
                    status = "FAILED"

        test_finished_at = datetime.now()
        duration_seconds = (test_finished_at - test_started_at).total_seconds()

        # Use the worst real exit code, fall back to -1 for error / 0 for success
        real_exit_codes = [c for c in run.exit_codes if c is not None]
        if real_exit_codes:
            worst_exit_code = max(real_exit_codes, key=lambda c: abs(c))
        else:
            worst_exit_code = -1 if status != "PASSED" else 0

        with self._state_lock:
            phase_issues = self._phase_issues[:]
            phase_warnings = self._phase_warnings[:]
            phase_max = dict(self._phase_max)

        if not commands:
            engine_label = ""
        elif len({command[0] for command in commands}) > 1:
            engine_label = "Multiple"
        else:
            engine_label = commands[0][0]
        command_line = " | ".join(subprocess.list2cmdline(c) for c in commands[:MAX_COMMANDS_LISTED])
        if len(commands) > MAX_COMMANDS_LISTED:
            command_line += f" | ... and {len(commands) - MAX_COMMANDS_LISTED} more runs, listed in the phase log"
        selected_routines = describe_selection(test.key, test.routines) if test.routines else ""

        meta = {
            "test_name": test.label,
            "test_key": test.key,
            "engine_name": engine_label,
            "command_line": command_line,
            "started_at": test_started_at.isoformat(),
            "finished_at": test_finished_at.isoformat(),
            "duration_seconds": duration_seconds,
            "exit_code": worst_exit_code,
            "status": status,
            "log_file_path": str(app_log_path),
            "native_engine_log_file_path": str(native_log_path) if native_log_path else None,
            "selected_ram_gb": test.ram_gb if test.key == "ram" else 0.0,
            "selected_vram_gb": test.vram_gb if test.key == "vram" else 0,
            "tested_hardware": dict(self._tested_hardware(test)),
            "phase_issues": phase_issues,
            "phase_warnings": phase_warnings,
            # CPU and RAM: "" when the automatic schedule ran, else the routines chosen for the phase.
            "selected_routines": selected_routines,
            "routine_results": routine_results,
        }

        try:
            self._append_engine_meta(meta)
        except OSError as exc:
            self._emit(EVENT_ALERT, message=f"Unable to write engine metadata: {exc}")

        self._emit(EVENT_PHASE_LOGS, meta=meta)

        return {
            "test_name": test.label,
            "engine_name": meta["engine_name"],
            "status": status,
            "duration_seconds": duration_seconds,
            "command_line": meta["command_line"],
            "log_file_path": meta["log_file_path"],
            "native_engine_log_file_path": meta["native_engine_log_file_path"],
            "max_cpu_temp_c": phase_max["cpu_temp"],
            "max_gpu_temp_c": phase_max["gpu_temp"],
            "max_ram_percent": phase_max["ram_load"],
            "selected_ram_gb": meta["selected_ram_gb"],
            "selected_vram_gb": meta["selected_vram_gb"],
            "selected_routines": selected_routines,
            "key": test.key,
            "label": test.label,
            "duration_minutes": test.duration_minutes
        }

    def _run_engines(self, run: PhaseRun, index: int, window_end: float, started_at: datetime) -> bool:
        """Start a phase's engines, or run number `index` of a CPU or RAM phase made of several, and
        watch them until the time is up. Returns True when they stopped well before that."""
        test = run.test
        step = run.steps[index] if run.steps else None
        stepped = run.by_run
        last = index >= len(run.steps) - 1
        later_seconds = sum(later.seconds for later in run.steps[index + 1:])
        source = EngineOutput()
        native_log = str(run.native_log_path) if run.native_log_path else ""
        where = test.label

        if step is None:
            seconds = test.duration_minutes * 60
        else:
            step = step.fitted(planned_run_seconds(step, index == 0, window_end - time.monotonic()))
            seconds = step.seconds
            self._phase_activity = step.label
        if step is not None and stepped:
            where = f"{test.label} - {step.label}"
            source = EngineOutput(step_index=index, label=step.label, skip_banner=index > 0)
            # y-cruncher starts its log file afresh on every run: each run writes its own, which is
            # then added to the phase's engine log.
            native_log = str(self._step_log_path(run))
            self._write_state_file(test.key, started_at, step.label)

        commands = self._build_commands(test, native_log, step=step)
        run.commands.extend(commands)
        if step is not None and stepped:
            header = f"Run {index + 1} of {len(run.steps)}: {step.label}, {test_names(step.algorithms)} for {format_seconds(seconds)}"
            run.lines.put(("note", f"[APP] {header}", None))
            run.lines.put(("note", f"[APP] $ {subprocess.list2cmdline(commands[0])}", None))
            self._emit(EVENT_STATUS, message=f"{test.label}: {header[0].lower()}{header[1:]}")

        processes = self._launch_test_processes(commands)
        run.steps_started = index + 1
        for process in processes:
            self._attach_engine_output(run, process, source)

        launch_time = time.monotonic()
        deadline = launch_time + seconds
        grace_seconds = max(
            ENGINE_EXIT_GRACE_SECONDS.get(engine_name(command).lower(), PROCESS_EXIT_GRACE_SECONDS)
            for command in commands
        )
        engine_names = {process.pid: engine_name(command) for process, command in zip(processes, commands)}
        grace_deadline = deadline + grace_seconds
        grace_announced = False
        exit_checked: set[int] = set()
        exit_codes: list[int | None] = []
        exit_flagged = False
        next_update = 0.0
        clock_set = not stepped

        while not self.stop_event.is_set():
            now = time.monotonic()
            if not clock_set and source.testing_since is not None:
                # The run's time counts from where y-cruncher's own clock started (see YCRUNCHER_TEST_START).
                clock_set = True
                waited = max(0.0, source.testing_since - launch_time)
                deadline += waited
                grace_deadline += waited
            if now >= next_update:
                # Once a second: the dashboard's clocks.
                next_update = now + 1.0
                remaining = max(0, int(math.ceil(deadline - now))) + later_seconds
                upcoming_seconds = sum(t.duration_minutes * 60 for t in self.planned_tests[self.active_phase_index:])
                finishing = last and now >= deadline
                self._emit(
                    EVENT_PHASE,
                    phase_index=self.active_phase_index,
                    total_phases=len(self.planned_tests),
                    label=test.label,
                    duration_minutes=test.duration_minutes,
                    remaining_seconds=remaining,
                    total_remaining_seconds=remaining + upcoming_seconds,
                    finishing=finishing,
                    finishing_remaining_seconds=max(0, int(math.ceil(grace_deadline - now))) if finishing else 0,
                    tested_hardware=self._tested_hardware(test),
                    activity=self._phase_activity,
                )

            # One poll per process per pass, so an engine that exits during the pass is still checked.
            exit_codes = [process.poll() for process in processes]
            for process, rc in zip(processes, exit_codes):
                if rc is None or process.pid in exit_checked or self.stop_event.is_set():
                    continue
                exit_checked.add(process.pid)
                engine = engine_names.get(process.pid, "engine")
                if rc != 0:
                    if now >= deadline:
                        when = f"{int(now - deadline)}s after completing the full {seconds}s test"
                    else:
                        when = f"after {int(now - launch_time)}s of the planned {seconds}s test"
                    exit_flagged = True
                    self._flag_phase_issue(
                        f"{where}: {engine} exited {when} with code {describe_exit_code(rc)}.",
                        run.notes,
                        step=source.step_index,
                    )
                elif deadline - now > PREMATURE_EXIT_TOLERANCE_SECONDS:
                    exit_flagged = True
                    ran_for = int(now - launch_time)
                    self._flag_phase_issue(
                        f"{where}: {engine} exited after {ran_for}s, before the planned {seconds}s test duration.",
                        run.notes,
                        step=source.step_index,
                    )

            if all(rc is not None for rc in exit_codes):
                break
            if now >= grace_deadline:
                break
            if last and now >= deadline and not grace_announced:
                grace_announced = True
                self._emit(
                    EVENT_STATUS,
                    message=f"{test.label}: duration reached, finishing (waiting up to {grace_seconds}s for engines to exit)...",
                )
            time.sleep(ENGINE_POLL_SECONDS)

        for process in processes:
            run.exit_codes.append(process.poll())
        exited = bool(exit_codes) and all(rc is not None for rc in exit_codes)
        ended_early = exited and deadline - time.monotonic() > PREMATURE_EXIT_TOLERANCE_SECONDS
        if step is not None and stepped and exited and not exit_flagged and not self.stop_event.is_set():
            # y-cruncher exited by itself, in time and with code 0: did it finish (see YCRUNCHER_RUN_END)?
            # Its output has been read to the end once its pipes are closed.
            output_deadline = time.monotonic() + RUN_OUTPUT_WAIT_SECONDS
            while run.streams_closed < run.streams_attached and time.monotonic() < output_deadline:
                time.sleep(0.05)
            if run.streams_closed >= run.streams_attached and not source.finished:
                self._flag_phase_issue(
                    f"{where}: y-cruncher stopped without finishing its test: it crashed or was killed.",
                    run.notes,
                    step=source.step_index,
                )
        if not last:
            # Nothing of this run may still load the processor during the next one.
            self._stop_active_processes()
        if step is not None and stepped:
            self._collect_step_log(run, step, index)
        return ended_early

    def _phase_steps(self, test: TestDefinition) -> list[RoutineStep]:
        """The y-cruncher runs a CPU or RAM phase is made of; none for the other phases."""
        if test.key not in ROUTINES:
            return []
        if test.key == "ram":
            # Sized now rather than at Start, from the memory Windows and other programs use at this moment.
            test.ram_gb = round(ram_test_size_gb(test.ram_fill_percent, test.ram_safety_margin_gb), 1)
            if test.ram_gb < RAM_TEST_MIN_GB:
                raise RuntimeError(
                    f"only {test.ram_gb:g} GB could be tested at {test.ram_fill_percent:g}% with a "
                    f"{test.ram_safety_margin_gb:g} GB safety margin; too much memory was already in use"
                )
            self._emit(
                EVENT_STATUS,
                message=f"{test.label}: testing {test.ram_gb:g} GB (fill to {test.ram_fill_percent:g}%, {test.ram_safety_margin_gb:g} GB safety margin)",
            )
        # The cores are needed where one is loaded at a time: by chosen single-core routines, and by
        # the automatic CPU schedule, which cycles the cores when the phase has room for it.
        per_core = test.key == "cpu" and (
            not test.routines
            or any(
                (routine := find_routine(test.key, selection.key)) is not None and routine.load != ALL_CORES
                for selection in test.routines
            )
        )
        try:
            steps = plan_steps(test.key, test.duration_minutes * 60, test.routines, cpu_cores() if per_core else [])
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        if test.routines:
            self._emit(EVENT_STATUS, message=f"{test.label}: chosen routines: {describe_selection(test.key, test.routines)}")
        return steps

    def _step_log_path(self, run: PhaseRun) -> Path:
        return self.logs_dir / f"{run.test.key}_ycruncher_run.log"

    def _collect_step_log(self, run: PhaseRun, step: RoutineStep, index: int) -> None:
        """Add the y-cruncher log of one run to the phase's engine log."""
        source = self._step_log_path(run)
        if run.native_log_path is None or not source.exists():
            return
        try:
            text = source.read_text(encoding="utf-8", errors="replace")
            with open(run.native_log_path, "a", encoding="utf-8") as handle:
                handle.write(f"===== Run {index + 1} of {len(run.steps)}: {step.label} =====\n{text.strip()}\n\n")
            source.unlink()
        except OSError as exc:
            self._emit(EVENT_STATUS, message=f"Could not collect the y-cruncher log of {step.label}: {exc}")

    def _routine_results(self, run: PhaseRun) -> list[dict[str, Any]]:
        """How each routine of a CPU or RAM phase went: passed, failed (and on which cores), or cut short."""
        with self._state_lock:
            failed_steps = set(self._phase_failed_steps)
        # The run that was under way when the phase was stopped (abort, thermal limit).
        interrupted = run.steps_started - 1 if self.stop_event.is_set() else None
        results: list[dict[str, Any]] = []
        for index, step in enumerate(run.steps):
            if not results or results[-1]["routine"] != step.routine:
                routine = find_routine(run.test.key, step.routine)
                results.append({
                    "routine": step.routine,
                    "title": routine.title if routine else AUTOMATIC_TITLE,
                    "runs": 0,
                    "runs_started": 0,
                    "seconds": 0,
                    "failed_cores": [],
                    "failed": False,
                    "interrupted": False,
                })
            result = results[-1]
            result["runs"] += 1
            result["seconds"] += step.seconds
            if index < run.steps_started:
                result["runs_started"] += 1
            if index == interrupted:
                result["interrupted"] = True
            if index in failed_steps:
                result["failed"] = True
                if step.core is not None:
                    label = step.label.split(": ", 1)[-1].split(", pass")[0]  # "core 3 (CPU 6)"
                    if label not in result["failed_cores"]:
                        result["failed_cores"].append(label)
        for result in results:
            if result["failed"]:
                result["status"] = "FAILED"
            elif result["runs_started"] == 0:
                result["status"] = "NOT RUN"
            elif result["runs_started"] < result["runs"] or result["interrupted"]:
                result["status"] = "STOPPED"
            else:
                result["status"] = "PASSED"
            del result["failed"], result["interrupted"]
        return results

    @staticmethod
    def _routine_result_lines(results: list[dict[str, Any]]) -> list[str]:
        lines = ["Routine results:"]
        for result in results:
            text = {"PASSED": "passed", "FAILED": "FAILED", "NOT RUN": "not run", "STOPPED": "stopped before it finished"}[result["status"]]
            if result["failed_cores"]:
                text += f" on {', '.join(result['failed_cores'])}"
            lines.append(f"  {result['title']} ({format_seconds(result['seconds'])}): {text}")
        return lines

    def _tested_hardware(self, test: TestDefinition) -> list[tuple[str, str]]:
        """The processor and/or graphics card a phase runs on, as (role, name) pairs for the dashboard."""
        devices: list[tuple[str, str]] = []
        if test.key in YCRUNCHER_TEST_KEYS:
            devices.append(("CPU", self.cpu_name or self.telemetry.mapped_hardware_name("cpu_temp") or "Unknown processor"))
        if test.key in FURMARK_TEST_KEYS:
            if not self._phase_gpu_name:
                self._phase_gpu_name = self._read_furmark_renderer(test.key)
                if self._phase_gpu_name:
                    self._emit(EVENT_STATUS, message=f"{test.label}: FurMark is rendering on {self._phase_gpu_name}")
            # Until FurMark has started, show the GPU whose temperature sensor is assigned.
            devices.append(("GPU", self._phase_gpu_name or self.telemetry.mapped_hardware_name("gpu_temp") or "Detecting..."))
        return devices

    def _read_furmark_renderer(self, test_key: str) -> str:
        suffix = self._furmark_log_suffix(test_key)
        for path in (self.engines_root / "FurMark").glob(f"*{suffix}*.txt"):
            try:
                match = FURMARK_RENDERER_PATTERN.search(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if match:
                # NVIDIA appends the bus and CPU extensions: "NVIDIA GeForce 940MX/PCIe/SSE2".
                return match.group(1).split("/")[0].strip()
        return ""

    def _start_event_watcher(self, test: TestDefinition, app_notes: list[str]) -> HardwareEventWatcher | None:
        def on_event(event: HardwareEvent, failure: bool) -> None:
            if self.manual_abort:
                return
            if failure:
                self._flag_phase_issue(f"{test.label}: {event.describe(failure)}", app_notes)
            else:
                self._flag_phase_warning(f"{test.label}: {event.describe(failure)}", app_notes)

        def on_unavailable(reason: str) -> None:
            if self._event_log_unavailable_reported:
                return
            self._event_log_unavailable_reported = True
            message = f"Windows event log check unavailable, hardware errors logged by Windows are not monitored: {reason}"
            app_notes.append(f"[APP] {message}")
            self._emit(EVENT_STATUS, message=message)

        if self._event_record_id is None:
            try:
                self._event_record_id = latest_record_id()
            except EventLogUnavailable as exc:
                on_unavailable(str(exc))
                return None
        watcher = HardwareEventWatcher(
            after_record_id=self._event_record_id,
            on_event=on_event,
            on_unavailable=on_unavailable,
            gpu_under_load=test.key in FURMARK_TEST_KEYS,
            report_warnings=self.report_event_log_warnings,
            query=query_hardware_events,
        )
        watcher.start()
        return watcher

    def _stop_event_watcher(self, watcher: HardwareEventWatcher) -> None:
        # The next phase picks up from here, so events between phases are not missed.
        watcher.stop()
        self._event_record_id = watcher.after_record_id

    def _flag_phase_issue(self, message: str, app_notes: list[str], step: int | None = None) -> None:
        self._record_issue(message, step=step)
        app_notes.append(f"[APP] {message}")
        self._emit(EVENT_ALERT, message=message)

    def _flag_phase_warning(self, message: str, app_notes: list[str]) -> None:
        """Something worth checking that does not fail the test or reach the certificate."""
        with self._state_lock:
            self.warnings.append(message)
            self._phase_warnings.append(message)
        app_notes.append(f"{WARNING_NOTE_PREFIX}{message}")
        self._emit(EVENT_WARNING, message=message)

    def _record_issue(self, message: str, phase: bool = True, step: int | None = None) -> None:
        """`step`: the run of a phase made of several that the issue belongs to."""
        with self._state_lock:
            self.issues.append(message)
            if phase:
                self._phase_issues.append(message)
            if step is not None:
                self._phase_failed_steps.add(step)

    @staticmethod
    def _append_notes_to_log(log_path: Path, notes: list[str]) -> None:
        if not notes:
            return
        try:
            with open(log_path, "a", encoding="utf-8") as handle:
                for note in notes:
                    handle.write(note + "\n")
        except OSError:
            pass

    def _append_engine_meta(self, meta: dict[str, Any]) -> None:
        meta_path = self.logs_dir / "engine_meta.json"
        existing = self.load_json(meta_path, [])
        if not isinstance(existing, list):
            existing = []
        existing.append(meta)
        self.save_json(meta_path, existing)

    def _launch_test_processes(self, commands: list[list[str]]) -> list[subprocess.Popen[str]]:
        processes: list[subprocess.Popen[str]] = []
        for command in commands:
            executable = Path(command[0])
            if not executable.is_file():
                raise FileNotFoundError(f"Engine executable not found: {executable}")
            self._emit(EVENT_LOG, message=f"$ {subprocess.list2cmdline(command)}")
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(executable.parent),
                creationflags=CREATE_NO_WINDOW,
            )
            processes.append(process)
            # Register immediately so an abort or thermal trip during launch also kills it.
            with self._monitor_lock:
                self.active_processes.append(process)
        return processes

    def _attach_engine_output(self, run: PhaseRun, process: subprocess.Popen[str], source: EngineOutput) -> None:
        """Feed an engine's stdout and stderr to the phase's log writer, one blocking reader per pipe."""
        for stream_name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            if stream is None:
                continue
            run.streams_attached += 1
            threading.Thread(
                target=self._pump_stream,
                args=(stream, stream_name, run.lines, source),
                name=f"engine-{stream_name}-reader",
                daemon=True,
            ).start()

    def _monitor_process_output(self, run: PhaseRun) -> None:
        # The pipe readers feed a queue; this thread is the single writer for the log file, the UI
        # queue and issue flagging. Engines can be attached while it runs (a phase of several runs).
        test_key = run.test.key
        with open(run.app_log_path, "a", encoding="utf-8") as f:
            drain_deadline: float | None = None
            while run.streams_closed < run.streams_attached or not run.done.is_set():
                if run.done.is_set():
                    if drain_deadline is None:
                        drain_deadline = time.monotonic() + MONITOR_DRAIN_SECONDS
                    elif time.monotonic() > drain_deadline:
                        break
                try:
                    item = run.lines.get(timeout=0.2)
                except queue.Empty:
                    continue
                if item is None:
                    run.streams_closed += 1
                    continue
                self._write_monitor_item(item, f, test_key)

            while True:
                try:
                    item = run.lines.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    self._write_monitor_item(item, f, test_key)

    def _write_monitor_item(self, item: tuple[str, str, EngineOutput | None], f: Any, test_key: str) -> None:
        stream_name, text, source = item
        if stream_name == "note":
            f.write(text + "\n")
            f.flush()
            return
        self._handle_engine_line(text.rstrip("\r\n"), f, stream_name, test_key, source)

    @staticmethod
    def _pump_stream(
        stream: Any,
        stream_name: str,
        line_queue: queue.Queue[tuple[str, str, EngineOutput | None] | None],
        source: EngineOutput | None = None,
    ) -> None:
        try:
            for line in stream:
                line_queue.put((stream_name, line, source))
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()  # a phase can start hundreds of engines; do not leave their pipes to the collector
            except (OSError, ValueError):
                pass
            line_queue.put(None)

    def _handle_engine_line(self, line: str, f: Any, stream_name: str, test_key: str = "", source: EngineOutput | None = None) -> None:
        if not line.strip():
            return

        full_line = f"{STDERR_PREFIX}{line}" if stream_name == "stderr" else line
        is_error = is_error_line(line, test_key)
        if source is not None and source.testing_since is None and line.startswith(YCRUNCHER_TEST_START):
            source.testing_since = time.monotonic()
        if source is not None and line.startswith(YCRUNCHER_RUN_END):
            source.finished = True
        if source is not None and source.skip_banner:
            # A later run of a phase: what y-cruncher says about the machine is in the log already.
            if line.startswith(YCRUNCHER_RUN_START):
                source.skip_banner = False
            elif not is_error:
                return

        self._emit(EVENT_LOG, message=full_line, is_error=is_error)
        f.write(full_line + "\n")
        f.flush()

        if is_error:
            # Every error line stays red in the console and the log; only the first few become issues.
            with self._state_lock:
                self._phase_engine_errors += 1
                listed = self._phase_engine_errors <= MAX_ENGINE_ERRORS_LISTED
                if source is not None and source.step_index is not None:
                    self._phase_failed_steps.add(source.step_index)
            if listed:
                during = f" ({source.label})" if source is not None and source.label else ""
                self._record_issue(f"Engine output flagged issue{during}: {line}")
                self._emit(EVENT_ALERT, message=f"Engine output error{during}: {line}")

    @staticmethod
    def _empty_phase_max() -> dict[str, float]:
        return {"cpu_temp": 0.0, "gpu_temp": 0.0, "ram_load": 0.0}

    def _handle_telemetry_sample(self, sample: TelemetrySample) -> None:
        self._emit(EVENT_TELEMETRY, sample=asdict(sample))
        if not self.session_active_event.is_set():
            return

        cpu_temp = sample.cpu_temp or 0.0
        gpu_temp = sample.gpu_temp or 0.0
        ram_load = sample.ram_load or 0.0
        cpu_power = sample.cpu_power or 0.0
        gpu_power = sample.gpu_power or 0.0
        total_power = cpu_power + gpu_power

        with self._state_lock:
            self.max_cpu_temp = max(self.max_cpu_temp, cpu_temp)
            self.max_gpu_temp = max(self.max_gpu_temp, gpu_temp)
            self.max_ram_load = max(self.max_ram_load, ram_load)
            self.max_cpu_power = max(self.max_cpu_power, cpu_power)
            self.max_gpu_power = max(self.max_gpu_power, gpu_power)
            self.max_total_power = max(self.max_total_power, total_power)
            self._phase_max["cpu_temp"] = max(self._phase_max["cpu_temp"], cpu_temp)
            self._phase_max["gpu_temp"] = max(self._phase_max["gpu_temp"], gpu_temp)
            self._phase_max["ram_load"] = max(self._phase_max["ram_load"], ram_load)

        if (
            (sample.cpu_temp is not None and sample.cpu_temp > self.cpu_temp_limit_c)
            or (sample.gpu_temp is not None and sample.gpu_temp > self.gpu_temp_limit_c)
        ):
            with self._state_lock:
                first_trip = THERMAL_ABORT_MESSAGE not in self.issues
                if first_trip:
                    self._record_issue(THERMAL_ABORT_MESSAGE)
            if first_trip:
                self._emit(EVENT_ALERT, message=THERMAL_ABORT_MESSAGE)
            self.session_active_event.clear()
            self.stop_event.set()
            self._stop_active_processes()

    def _handle_telemetry_error(self, exc: Exception) -> None:
        message = f"Telemetry error: {exc}"
        session_running = self.session_active_event.is_set()
        with self._state_lock:
            if message not in self.issues:
                self._record_issue(message, phase=session_running)
        self._emit(EVENT_ALERT, message=message)
        # Without telemetry the thermal kill switch is blind, so stop any running test.
        self.session_active_event.clear()
        self.stop_event.set()
        self._stop_active_processes()

    def _finalize_session(self, settings: dict[str, Any], aborted: bool = False) -> SessionSummary:
        if aborted and not any(result["status"] == "ABORTED" for result in self.test_results):
            if self.active_test_key:
                label = self._test_catalog()[self.active_test_key]
                self.test_results.append(
                    {"key": self.active_test_key, "test_name": label, "label": label, "duration_minutes": 0, "status": "ABORTED", "selected_ram_gb": 0.0}
                )

        with self._state_lock:
            issues = self.issues[:]
            warnings = self.warnings[:]
            maxima = {
                "max_cpu_temp": self.max_cpu_temp,
                "max_gpu_temp": self.max_gpu_temp,
                "max_ram_load": self.max_ram_load,
                "max_cpu_power": self.max_cpu_power,
                "max_gpu_power": self.max_gpu_power,
                "max_total_power": self.max_total_power,
            }

        clean_run = (
            not aborted
            and bool(self.test_results)
            and not issues
            and all(result["status"] == "PASSED" for result in self.test_results)
        )
        if aborted:
            verdict = "ABORTED"
        else:
            verdict = "CERTIFIED STABLE" if clean_run else "UNSTABLE"
        completed_at = datetime.now()

        # Build the final run summary JSON artifact
        summary = SessionSummary(
            run_id=self.run_id,
            started_at=self.started_at.isoformat() if self.started_at else completed_at.isoformat(),
            completed_at=completed_at,
            machine_name=socket.gethostname(),
            tests=self.test_results,
            issues=issues or ["No issues recorded."],
            clean_run=clean_run,
            verdict=verdict,
            event_log_monitored=os.name == "nt" and not self._event_log_unavailable_reported,
            warnings=warnings,
            **maxima,
        )

        if self.generate_report and not aborted:
            report_path = self._build_report_path(settings, completed_at)
            try:
                build_stability_report(report_path, settings, asdict(summary))
                summary.report_path = str(report_path)
            except Exception as exc:
                # A report failure (locked file, bad logo, full disk) must not lose the run results.
                summary.report_error = f"Certificate generation failed: {exc}"
                self._emit(EVENT_ALERT, message=summary.report_error)

        summary_payload = asdict(summary)
        summary_payload["completed_at"] = completed_at.isoformat()
        summary_payload["final_verdict"] = verdict

        if self.run_dir is not None:
            self.save_json(self.run_dir / "run_summary.json", summary_payload)
            self.save_json(
                self.run_dir / "telemetry_summary.json",
                {
                    "run_id": self.run_id,
                    **maxima,
                    "cpu_temp_limit_c": self.cpu_temp_limit_c,
                    "gpu_temp_limit_c": self.gpu_temp_limit_c,
                    "phases": [
                        {
                            "test_name": result.get("test_name", result.get("label", "")),
                            "max_cpu_temp_c": result.get("max_cpu_temp_c", 0.0),
                            "max_gpu_temp_c": result.get("max_gpu_temp_c", 0.0),
                            "max_ram_percent": result.get("max_ram_percent", 0.0),
                        }
                        for result in self.test_results
                    ],
                },
            )

        return summary

    def _build_report_path(self, settings: dict[str, Any], completed_at: datetime) -> Path:
        customer_name = ""
        if settings.get("include_customer_name") and settings.get("customer_name"):
            customer_name = self._sanitize_report_filename_component(str(settings["customer_name"]))

        machine_name = ""
        if settings.get("include_machine_name") and settings.get("certificate_machine_name"):
            machine_name = self._sanitize_report_filename_component(str(settings["certificate_machine_name"]))

        if not customer_name:
            stem = f"stability_certificate_{completed_at.strftime('%Y%m%d_%H%M%S')}"
        elif machine_name:
            stem = f"{customer_name}_{machine_name}_{completed_at.strftime('%d%m%Y_%H%M')}"
        else:
            stem = f"{customer_name}_{completed_at.strftime('%d%m%Y_%H%M')}"

        # Never overwrite an earlier certificate (or fail on one open in a PDF viewer).
        candidate = self.report_dir / f"{stem}.pdf"
        suffix = 2
        while candidate.exists():
            candidate = self.report_dir / f"{stem}_{suffix}.pdf"
            suffix += 1
        return candidate

    @staticmethod
    def _sanitize_report_filename_component(value: str) -> str:
        sanitized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", value).strip()
        sanitized = re.sub(r"\s+", "", sanitized)
        sanitized = sanitized.rstrip(".")
        return sanitized

    def _build_plan(
        self,
        selections: dict[str, int],
        ram_fill_percent: float,
        ram_safety_margin_gb: float,
        target_drive: str,
        gpu_resolution: str,
        vram_gb: int = 0,
        routines: dict[str, list[RoutineSelection]] | None = None,
    ) -> list[TestDefinition]:
        catalog = self._test_catalog()
        plan = []
        core_count: int | None = None
        for key in ("cpu", "ram", "gpu", "vram", "storage_read", "storage_write", "psu"):
            duration = int(selections.get(key, 0) or 0)
            if duration <= 0:
                continue
            chosen = tuple((routines or {}).get(key) or ()) if key in ROUTINES else ()
            if chosen:
                if core_count is None:
                    core_count = len(cpu_cores())
                try:
                    check_selection(key, chosen, core_count)
                except ValueError as exc:
                    raise RuntimeError(f"{catalog[key]}: {exc}.") from exc
                # Chosen routines each have their own time; the phase lasts as long as they add up to.
                duration = sum(selection.minutes for selection in chosen)
            plan.append(TestDefinition(
                key=key, label=catalog[key], duration_minutes=duration,
                ram_fill_percent=ram_fill_percent, ram_safety_margin_gb=ram_safety_margin_gb,
                target_drive=target_drive, gpu_resolution=gpu_resolution, vram_gb=vram_gb,
                routines=chosen,
            ))
        if not plan:
            raise RuntimeError("Select at least one test with a duration greater than zero.")
        if any(test.key == "ram" for test in plan):
            low, high = RAM_FILL_PERCENT_RANGE
            if not (math.isfinite(ram_fill_percent) and low <= ram_fill_percent <= high):
                raise RuntimeError(f"RAM fill must be between {low:g} and {high:g}%.")
            if not (math.isfinite(ram_safety_margin_gb) and ram_safety_margin_gb >= RAM_SAFETY_MARGIN_MIN_GB):
                raise RuntimeError(f"RAM safety margin must be at least {RAM_SAFETY_MARGIN_MIN_GB:g} GB.")
        if any(test.key == "vram" for test in plan) and vram_gb not in FURMARK_VRAM_TEST_SIZES_GB:
            sizes = ", ".join(str(size) for size in FURMARK_VRAM_TEST_SIZES_GB)
            raise RuntimeError(f"VRAM to test must be one of: {sizes} GB.")
        return plan

    @staticmethod
    def _test_catalog() -> dict[str, str]:
        return {
            "cpu": "CPU Stress",
            "ram": "RAM Stress",
            "gpu": "GPU Stress",
            "vram": "GPU Memory (VRAM) Stress",
            "storage_read": "Storage Stress (Read)",
            "storage_write": "Storage Stress (Write)",
            "psu": "PSU / System Stress",
        }

    def _build_commands(self, test: TestDefinition, native_log: str, step: RoutineStep | None = None) -> list[list[str]]:
        """The engines of a phase; for a CPU or RAM phase, the y-cruncher run `step` (see _phase_steps)."""
        seconds = test.duration_minutes * 60
        if test.key in ROUTINES:
            if step is None:
                # Asked for the phase as a whole: the run that rotates its all-core tests.
                step = self._phase_steps(test)[-1]
                step = step.fitted(step.seconds)
            return [self._build_step_command(test, step, native_log)]
        if test.key == "gpu":
            return [self._build_furmark_command(seconds, test.gpu_resolution, self._furmark_log_suffix(test.key))]
        if test.key == "vram":
            return [self._build_furmark_command(seconds, test.gpu_resolution, self._furmark_log_suffix(test.key), vram_gb=test.vram_gb)]
        if test.key == "storage_read":
            return [self._build_diskspd_command(seconds, is_write=False, target_drive=test.target_drive)]
        if test.key == "storage_write":
            return [self._build_diskspd_command(seconds, is_write=True, target_drive=test.target_drive)]
        if test.key == "psu":
            return [
                self._build_ycruncher_command(seconds, native_log, memory_mb=None, algorithms=select_ycruncher_tests("psu", seconds)),
                self._build_furmark_command(seconds, test.gpu_resolution, self._furmark_log_suffix(test.key)),
            ]
        raise RuntimeError(f"Unsupported test: {test.key}")

    def _ycruncher_executable(self) -> Path:
        return self.engines_root / "y-cruncher" / "y-cruncher.exe"

    def _build_step_command(self, test: TestDefinition, step: RoutineStep, native_log: str) -> list[str]:
        """One y-cruncher run of a CPU or RAM phase; `step` is timed already (RoutineStep.fitted)."""
        if step.cpus:
            # Loading chosen cores only: the stress command line cannot say that, a configuration file can.
            config_path = self.logs_dir / f"{test.key}_ycruncher_run.cfg"
            config_path.write_text(
                ycruncher_stress_config(step.cpus, step.algorithms, step.seconds_per_test, step.seconds, PER_CORE_MEMORY_BYTES),
                encoding="utf-8",
            )
            return [*self._ycruncher_base_command(native_log), "config", str(config_path)]
        memory_mb = int(test.ram_gb * 1024) if test.key == "ram" else None
        return self._build_ycruncher_command(step.seconds, native_log, memory_mb, step.algorithms, step.seconds_per_test)

    def _ycruncher_base_command(self, native_log: str) -> list[str]:
        command = [
            str(self._ycruncher_executable()),
            "skip-warnings",
            "pause:-1",
            "status:none",
        ]
        if native_log:
            command.append(f"logfile:{native_log}")
        return command

    def _build_ycruncher_command(
        self,
        duration_seconds: int,
        native_log: str,
        memory_mb: int | None,
        algorithms: tuple[str, ...],
        per_test_seconds: int = 0,
    ) -> list[str]:
        command = self._ycruncher_base_command(native_log)

        # -D is per algorithm, -TL bounds the whole run. Split the time across the algorithms so
        # short phases run the whole schedule instead of spending the entire run in the first test.
        if per_test_seconds <= 0:
            per_test_seconds = RoutineStep(AUTOMATIC, "", algorithms, duration_seconds).fitted(duration_seconds).seconds_per_test
        command.extend([
            "stress",
            f"-D:{per_test_seconds}",
            f"-TL:{duration_seconds}",
        ])

        if memory_mb is not None:
            command.append(f"-M:{memory_mb}m")
        else:
            command.append("-M:2g")

        command.extend(algorithms)
        return command

    @staticmethod
    def parse_resolution(resolution: str) -> tuple[int, int] | None:
        match = re.fullmatch(r"\s*(\d{3,5})\s*[xX]\s*(\d{3,5})\s*", resolution or "")
        if not match:
            return None
        return int(match.group(1)), int(match.group(2))

    def _furmark_log_suffix(self, test_key: str) -> str:
        return f"_{self.run_id}_{test_key}"

    def _build_furmark_command(self, duration_seconds: int, resolution: str, log_suffix: str, vram_gb: int = 0) -> list[str]:
        executable = self.engines_root / "FurMark" / "furmark.exe"
        width, height = self.parse_resolution(resolution) or (1280, 720)

        # The artifact scanner checks rendered frames for corruption: the GPU equivalent of
        # y-cruncher's result verification. Its reports can go to FurMark's own log file rather
        # than stdout, so traces stay enabled (with a per-run suffix) and the log is collected.
        command = [
            str(executable),
            "--demo",
            "furmark-gl",
            "--width",
            str(width),
            "--height",
            str(height),
            "--max-time",
            str(duration_seconds),
            "--no-score-box",
            "--artifact-scanner",
            "--logfile-suffix",
            log_suffix,
            "--gpu-monitor-print",
            "--no-osi",
            "--no-resize",
            "--hpgfx",
            "1",
        ]
        if vram_gb:
            # Fills that much video memory with FurMark data, read back every frame; corrupted memory
            # shows up as artifacts. Only the OpenGL demo supports it.
            command.extend(["--furmark-vram-test-gb", str(vram_gb)])
        return command

    @staticmethod
    def _diskspd_target_dir(target_drive: str) -> Path:
        drive_path = Path(target_drive) if target_drive else Path(tempfile.gettempdir())
        return drive_path / "stress_tester_diskspd"

    def _build_diskspd_command(self, duration_seconds: int, is_write: bool, target_drive: str) -> list[str]:
        executable = self.engines_root / "DiskSpd" / "amd64" / "diskspd.exe"
        temp_dir = self._diskspd_target_dir(target_drive)
        temp_dir.mkdir(parents=True, exist_ok=True)
        target = temp_dir / "diskspd_testfile.dat"

        # A small file is served from the drive's DRAM/SLC cache and never loads the flash or
        # the controller for long; size it up to DISKSPD_MAX_FILE_GIB within the free space.
        free_gib = shutil.disk_usage(temp_dir).free / (1024 ** 3)
        file_gib = int(max(1, min(DISKSPD_MAX_FILE_GIB, free_gib * DISKSPD_FREE_SPACE_FRACTION)))

        command = [
            str(executable),
            "-b64K",
            # 4 threads x 32 outstanding I/Os saturates NVMe drives (the old 2 x 4 left them idle),
            # which is what brings out thermal throttling and controller or link instability.
            "-o32",
            "-t4",
            "-r",
            f"-d{duration_seconds}",
            "-Sh",
            "-w100" if is_write else "-w0",
            "-L",
            f"-c{file_gib}G",
        ]
        if is_write:
            # Random, incompressible data so compressing/deduplicating controllers do real work.
            command.append("-Z1M")
        command.append(str(target))
        return command

    def _collect_furmark_log(self, test_key: str, started_at: datetime) -> tuple[Path | None, list[str]]:
        """Move FurMark's own log for this phase into the run's logs and return any artifact reports."""
        furmark_dir = self.engines_root / "FurMark"
        suffix = self._furmark_log_suffix(test_key)
        started = started_at.timestamp()

        def modified(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        candidates = [path for path in furmark_dir.glob("*.txt") if suffix in path.name]
        per_run_file = bool(candidates)
        if not candidates:
            # Fall back to the default log name in case the suffix was not applied.
            candidates = [path for path in furmark_dir.glob("_furmark_log*.txt") if modified(path) >= started]
        if not candidates:
            return None, []

        source = max(candidates, key=modified)
        destination = self.logs_dir / f"{test_key}_furmark.log"
        try:
            if per_run_file:
                shutil.move(str(source), str(destination))  # don't pile per-run logs up in Engines\FurMark
            else:
                shutil.copyfile(source, destination)
            text = destination.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self._emit(EVENT_STATUS, message=f"Could not collect the FurMark log: {exc}")
            return None, []
        return destination, [line.strip() for line in text.splitlines() if FURMARK_ARTIFACT_PATTERN.search(line)]

    def _cleanup_diskspd_target(self, target_drive: str) -> None:
        # Don't leave a multi-GB scratch file on the customer's drive.
        temp_dir = self._diskspd_target_dir(target_drive)
        try:
            (temp_dir / "diskspd_testfile.dat").unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            self._emit(EVENT_STATUS, message=f"Could not remove DiskSpd test file: {exc}")
            return
        try:
            temp_dir.rmdir()
        except OSError:
            pass

    def _write_state_file(self, current_test: str, phase_started_at: datetime | None = None, current_step: str = "") -> None:
        self.save_json(
            self.state_path,
            {
                "status": "running",
                "current_test": current_test,
                # The run a phase of several was in: after a crash it names the routine and the core.
                "current_step": current_step,
                "run_id": self.run_id,
                # Crash recovery lists the Windows events logged after this one.
                "event_record_id": self._event_record_id,
                "phase_started_at": phase_started_at.isoformat() if phase_started_at else "",
                # Tells a Windows restart apart from the app alone going away (see _crash_restarted).
                "boot_time": read_boot_time(),
            },
        )

    def _emit(self, event_type: str, **payload: Any) -> None:
        self.event_queue.put({"type": event_type, **payload})

    def _ensure_telemetry_thread(self) -> None:
        if self.telemetry_thread and self.telemetry_thread.is_alive():
            return

        self.telemetry_stop_event.clear()
        self.telemetry_thread = threading.Thread(
            target=self.telemetry.run_polling_loop,
            args=(self.telemetry_stop_event, self._handle_telemetry_sample),
            kwargs={"error_callback": self._handle_telemetry_error},
            name="telemetry-worker",
            daemon=True,
        )
        self.telemetry_thread.start()

    def _stop_active_processes(self) -> None:
        with self._monitor_lock:
            processes = self.active_processes
            self.active_processes = []

        for process in processes:
            if process.poll() is not None:
                continue
            try:
                parent = psutil.Process(process.pid)
                for child in parent.children(recursive=True):
                    try:
                        child.kill()
                    except psutil.Error:
                        pass
            except psutil.Error:
                pass

            try:
                process.kill()
            except OSError:
                pass

        for process in processes:
            try:
                process.wait(timeout=PROCESS_KILL_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                pass
