"""Orchestrator pieces: exit codes, engine commands, output handling, crash recovery and the state
file. And CPU and RAM phases made of chosen routines: the plan, the y-cruncher runs and their results.

They run on Windows and, for development, on any system with Python: the engines are stood in
for by a Python script."""

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import orchestrator
from orchestrator import (
    EngineOutput,
    StressOrchestrator,
    TestDefinition,
    describe_exit_code,
    format_seconds,
    is_error_line,
    planned_run_seconds,
)
from routines import CORE_CYCLE, SINGLE_CORE, RoutineSelection, RoutineStep
from sysinfo import CpuCore


class ExitCodeTest(unittest.TestCase):
    def test_windows_status_codes_are_explained(self) -> None:
        self.assertEqual(describe_exit_code(0), "0 (success)")
        self.assertIn("access violation", describe_exit_code(0xC0000005))
        self.assertIn("access violation", describe_exit_code(-1073741819))  # the same code, signed
        self.assertIn("illegal instruction", describe_exit_code(0xC000001D))
        self.assertIn("unrecognized Windows error", describe_exit_code(0xC0001234))
        self.assertEqual(describe_exit_code(2), "2 (error code reported by the engine)")
        self.assertIn("still running", describe_exit_code(None))


class OutputTest(unittest.TestCase):
    def test_error_lines(self) -> None:
        self.assertTrue(is_error_line("Running VT3: Failed - Loss of Precision", "cpu"))
        self.assertFalse(is_error_line("Running VT3: Passed  Test Speed: 3.79 * 10^09 bits / sec", "cpu"))
        self.assertTrue(is_error_line("     max |  12000.123 |       N/A |  12000.123", "storage_read"))
        self.assertFalse(is_error_line("     max |     12.345 |       N/A |     12.345", "storage_read"))
        self.assertTrue(is_error_line("total:  error count: 3", "storage_write"))
        self.assertTrue(is_error_line("*** Artifact found at position: [10 ; 20] - total artifacts: 1 ***", "gpu"))


class OrchestratorTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "Engines" / "FurMark").mkdir(parents=True)
        self.orchestrator = StressOrchestrator(self.root)
        self.orchestrator.run_id = "20261112_150000"
        self.orchestrator.logs_dir = self.root / "results" / self.orchestrator.run_id / "logs"
        self.orchestrator.logs_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def events(self) -> list[dict]:
        events = []
        while not self.orchestrator.event_queue.empty():
            events.append(self.orchestrator.event_queue.get_nowait())
        return events


class CommandTest(OrchestratorTestCase):
    def test_ycruncher_command(self) -> None:
        command = self.orchestrator._build_ycruncher_command(600, r"C:\r\cpu_ycruncher.log", None, ("SFTv4", "BKT"))
        self.assertEqual(command[0], str(self.root / "Engines" / "y-cruncher" / "y-cruncher.exe"))
        self.assertIn(r"logfile:C:\r\cpu_ycruncher.log", command)
        self.assertEqual(command[command.index("stress"):], ["stress", "-D:300", "-TL:600", "-M:2g", "SFTv4", "BKT"])

    def test_furmark_command(self) -> None:
        command = self.orchestrator._build_furmark_command(300, "1920x1080", "_r1_vram", vram_gb=4)
        self.assertEqual(command[0], str(self.root / "Engines" / "FurMark" / "furmark.exe"))
        self.assertEqual(command[command.index("--width") + 1], "1920")
        self.assertEqual(command[command.index("--hpgfx") + 1], "1")
        self.assertEqual(command[-2:], ["--furmark-vram-test-gb", "4"])

    def test_diskspd_command_uses_the_chosen_drive(self) -> None:
        drive = self.root / "drive"
        command = self.orchestrator._build_diskspd_command(120, is_write=True, target_drive=str(drive))
        self.assertEqual(Path(command[-1]), drive / "stress_tester_diskspd" / "diskspd_testfile.dat")
        self.assertIn("-w100", command)
        self.assertIn("-d120", command)
        self.orchestrator._cleanup_diskspd_target(str(drive))
        self.assertFalse((drive / "stress_tester_diskspd").exists())


class StateAndRecoveryTest(OrchestratorTestCase):
    def test_state_file_records_boot_time_and_record_id(self) -> None:
        self.orchestrator._event_record_id = 1234
        with mock.patch.object(orchestrator, "read_boot_time", return_value=1764590000.5):
            self.orchestrator._write_state_file("ram", datetime(2026, 11, 12, 15, 0))
        state = json.loads(self.orchestrator.state_path.read_text())
        self.assertEqual(state["event_record_id"], 1234)
        self.assertEqual(state["boot_time"], 1764590000.5)
        self.assertEqual(state["phase_started_at"], "2026-11-12T15:00:00")

    def recover(self, recorded_boot_time: float | None, current_boot_time: float = 1764590000.0) -> dict:
        state = {"status": "running", "current_test": "psu", "run_id": self.orchestrator.run_id, "event_record_id": None}
        if recorded_boot_time is not None:
            state["boot_time"] = recorded_boot_time
        self.orchestrator.save_json(self.orchestrator.state_path, state)
        with mock.patch.object(orchestrator, "read_boot_time", return_value=current_boot_time):
            return self.orchestrator.check_crash_recovery()

    def test_crash_with_restart(self) -> None:
        state = self.recover(1764500000.0)
        self.assertTrue(state["system_restarted"])
        summary = json.loads(Path(state["summary_path"]).read_text())
        self.assertEqual(summary["tests"][-1]["status"], "FAILED (System Crash)")
        self.assertIn("System crash detected", summary["issues"][0])
        self.assertFalse(self.orchestrator.state_path.exists())

    def test_app_killed_without_restart(self) -> None:
        # Windows reads its boot time a little differently each time; that is not a restart.
        state = self.recover(1764590001.7)
        self.assertIs(state["system_restarted"], False)
        summary = json.loads(Path(state["summary_path"]).read_text())
        self.assertIn("system kept running", summary["issues"][0])

    def test_state_from_an_older_version_says_crash(self) -> None:
        state = self.recover(None)
        self.assertIsNone(state["system_restarted"])
        summary = json.loads(Path(state["summary_path"]).read_text())
        self.assertIn("System crash detected", summary["issues"][0])


# Stands in for y-cruncher, with the output of the real one (version 0.8.7, taken from runs whose
# memory was corrupted while they tested, and whose worker was killed), exiting with code 0
# whatever happens. Loading logical CPU 4 alone gives a wrong result, loading CPU 6 alone gets
# the worker killed.
FAKE_YCRUNCHER = r'''
import sys
import time

args = sys.argv[1:]
config = ""
for index, argument in enumerate(args):
    if argument.startswith("logfile:"):
        with open(argument[len("logfile:"):], "w") as handle:
            handle.write("engine log: " + " ".join(args) + "\n")
    if index and args[index - 1] == "config":
        config = argument
text = open(config).read() if config else ""
print("y-cruncher v0.8.7 Build 9547")
print("Hardware Features:")
print("  6   Stop on Error:      Enabled")
print("Allocating Memory...")
print("Iteration: 0  Total Elapsed Time: 0.000 seconds  ( 0.000 minutes )", flush=True)
if "LogicalCores : [4]" in text:
    print("Exception Encountered: AlgorithmFailedException")
    print("Checksum Mismatch")
    print("Error(s) encountered on logical core 4.")
    print("Error encountered.  Total Elapsed Time: 0.000 seconds  ( 0.000 minutes )")
    print("Stopping test...")
    print("Running BKT: Failed  Test Speed:  5.7 * 10^08  bits / sec")
    print("Test Finished. Waiting for threads to terminate...")
    print("Exception Encountered: StressTestFailedException")
    print("Stress test failed with 1 error.")
    sys.exit(0)
time.sleep(0.2)
if "LogicalCores : [6]" in text:
    print("Killed", file=sys.stderr)
    sys.exit(0)
print("Running BKT: Passed  Test Speed:  1 * 10^09  bits / sec")
print("Test Finished. Waiting for threads to terminate...")
'''


class RoutinePlanTest(OrchestratorTestCase):
    CORES = [CpuCore(index, (index * 2, index * 2 + 1)) for index in range(6)]

    def plan(self, minutes: dict[str, int], routines: dict | None = None) -> list[TestDefinition]:
        with mock.patch.object(orchestrator, "cpu_cores", return_value=self.CORES):
            return self.orchestrator._build_plan(minutes, 90.0, 2.0, "", "1280x720", 0, routines)

    def test_automatic_phase_keeps_its_minutes(self) -> None:
        (cpu,) = self.plan({"cpu": 10})
        self.assertEqual((cpu.duration_minutes, cpu.routines), (10, ()))

    def test_chosen_routines_set_the_length_of_the_phase(self) -> None:
        chosen = [RoutineSelection("SFTv4", 5), RoutineSelection(SINGLE_CORE, 3), RoutineSelection(CORE_CYCLE, 12)]
        cpu, ram, gpu = self.plan({"cpu": 99, "ram": 5, "gpu": 5}, {"cpu": chosen, "gpu": [RoutineSelection("SFTv4", 1)]})
        self.assertEqual((cpu.duration_minutes, cpu.routines), (20, tuple(chosen)))
        self.assertEqual((ram.duration_minutes, ram.routines), (5, ()))
        self.assertEqual((gpu.duration_minutes, gpu.routines), (5, ()))  # only CPU and RAM have routines

    def test_a_selection_that_cannot_run_stops_the_start(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "CPU Stress: Core cycling needs a whole number of minutes greater than zero"):
            self.plan({"cpu": 5}, {"cpu": [RoutineSelection(CORE_CYCLE, 0)]})
        with self.assertRaisesRegex(RuntimeError, "CPU Stress: Single core: this processor has no core 6"):
            self.plan({"cpu": 5}, {"cpu": [RoutineSelection(SINGLE_CORE, 5, core=6)]})
        with self.assertRaisesRegex(RuntimeError, "RAM Stress: 'BKT' is not a routine of this phase"):
            self.plan({"ram": 5}, {"ram": [RoutineSelection("BKT", 5)]})

    def test_all_core_commands_are_unchanged(self) -> None:
        # A processor whose cores are not known (or a single core) has nothing to cycle.
        cpu = TestDefinition("cpu", "CPU Stress", 10)
        with mock.patch.object(orchestrator, "cpu_cores", return_value=[]):
            (command,) = self.orchestrator._build_commands(cpu, r"C:\r\cpu_ycruncher.log")
        self.assertEqual(
            command[command.index("stress"):],
            ["stress", "-D:100", "-TL:600", "-M:2g", "BKT", "SFTv4", "SNT", "SVT", "NTT63", "VT3"],
        )
        long_psu = self.orchestrator._build_ycruncher_command(31 * 60, "", None, ("SFTv4", "SNT", "SVT"))
        self.assertEqual(long_psu[long_psu.index("stress"):], ["stress", "-D:300", "-TL:1860", "-M:2g", "SFTv4", "SNT", "SVT"])
        psu = TestDefinition("psu", "PSU / System Stress", 3)
        ycruncher, furmark = self.orchestrator._build_commands(psu, "")
        self.assertEqual(ycruncher[ycruncher.index("stress"):], ["stress", "-D:60", "-TL:180", "-M:2g", "SFTv4", "SNT", "SVT"])
        self.assertEqual(Path(furmark[0]).name, "furmark.exe")

    def test_automatic_cpu_phase_cycles_the_cores_then_rotates_the_all_core_tests(self) -> None:
        cpu = TestDefinition("cpu", "CPU Stress", 10)
        with mock.patch.object(orchestrator, "cpu_cores", return_value=self.CORES):
            steps = self.orchestrator._phase_steps(cpu)
            (command,) = self.orchestrator._build_commands(cpu, "")
        self.assertEqual([step.cpus for step in steps[:-1]], [(0,), (2,), (4,), (6,), (8,), (10,)])
        self.assertEqual(sum(step.seconds for step in steps), 600)
        self.assertEqual(
            command[command.index("stress"):],
            ["stress", "-D:85", "-TL:514", "-M:2g", "BKT", "SFTv4", "SNT", "SVT", "NTT63", "VT3"],
        )
        # A RAM phase has no core to load alone.
        ram = TestDefinition("ram", "RAM Stress", 6)
        with mock.patch.object(orchestrator, "cpu_cores", return_value=self.CORES), mock.patch.object(
            orchestrator, "ram_test_size_gb", return_value=11.3
        ):
            (step,) = self.orchestrator._phase_steps(ram)
        self.assertEqual((step.cpus, step.seconds, step.algorithms), ((), 360, ("FFTv4", "NTT63", "VT3")))

    def test_chosen_all_core_routine_is_a_stress_command(self) -> None:
        cpu = TestDefinition("cpu", "CPU Stress", 7, routines=(RoutineSelection("SFTv4", 7),))
        step = RoutineStep("SFTv4", "SFTv4 on all cores", ("SFTv4",), 420).fitted(420)
        (command,) = self.orchestrator._build_commands(cpu, "", step=step)
        self.assertEqual(command[command.index("stress"):], ["stress", "-D:210", "-TL:420", "-M:2g", "SFTv4"])
        ram = TestDefinition("ram", "RAM Stress", 5, ram_gb=11.3, routines=(RoutineSelection("FFTv4", 5),))
        step = RoutineStep("FFTv4", "FFTv4 on all cores", ("FFTv4",), 300).fitted(300)
        (command,) = self.orchestrator._build_commands(ram, "", step=step)
        self.assertEqual(command[command.index("stress"):], ["stress", "-D:300", "-TL:300", "-M:11571m", "FFTv4"])

    def test_one_core_is_loaded_through_a_configuration_file(self) -> None:
        cpu = TestDefinition("cpu", "CPU Stress", 1, routines=(RoutineSelection(CORE_CYCLE, 1),))
        step = RoutineStep(CORE_CYCLE, "Core cycling: core 3 (CPU 6)", ("BKT", "SFTv4"), 10, (6,), 3).fitted(10)
        (command,) = self.orchestrator._build_commands(cpu, r"C:\r\run.log", step=step)
        config = self.orchestrator.logs_dir / "cpu_ycruncher_run.cfg"
        self.assertEqual(command[-2:], ["config", str(config)])
        self.assertIn(r"logfile:C:\r\run.log", command)
        self.assertNotIn("stress", command)
        text = config.read_text()
        self.assertIn("LogicalCores : [6]", text)
        self.assertIn("SecondsPerTest : 5", text)
        self.assertIn("SecondsTotal : 10", text)

    def test_a_run_that_starts_late_is_shortened_unless_the_operator_set_its_time(self) -> None:
        shared = RoutineStep(CORE_CYCLE, "Core cycling: core 1 (CPU 2)", ("BKT", "SFTv4"), 50, (2,), 1)
        self.assertEqual(planned_run_seconds(shared, True, 0), 50)       # the first run: as planned
        self.assertEqual(planned_run_seconds(shared, False, 50.2), 50)
        self.assertEqual(planned_run_seconds(shared, False, 47.6), 48)   # the run before it finished late
        self.assertEqual(planned_run_seconds(shared, False, 80), 50)     # the run before it failed early
        self.assertEqual(planned_run_seconds(shared, False, -30), 5)
        turn = RoutineStep(CORE_CYCLE, "Core cycling: core 1 (CPU 2)", ("BKT", "SFTv4"), 10, (2,), 1, fixed=True)
        self.assertEqual([planned_run_seconds(turn, False, left) for left in (10.0, 7.4, -3.0)], [10, 10, 10])

    def test_the_time_per_core_must_let_every_core_have_a_turn(self) -> None:
        chosen = [RoutineSelection(CORE_CYCLE, 2, turn_seconds=10)]
        (cpu,) = self.plan({"cpu": 1}, {"cpu": chosen})
        self.assertEqual((cpu.duration_minutes, cpu.routines[0].turn_seconds), (2, 10))
        with self.assertRaisesRegex(RuntimeError, r"CPU Stress: Core cycling needs at least 3 min on this processor \(6 cores, 30 seconds each\)"):
            self.plan({"cpu": 1}, {"cpu": [RoutineSelection(CORE_CYCLE, 2, turn_seconds=30)]})

    def test_chosen_cores_must_exist_and_fit_the_time(self) -> None:
        (cpu,) = self.plan({"cpu": 1}, {"cpu": [RoutineSelection(CORE_CYCLE, 1, cores=(1, 4))]})
        self.assertEqual(cpu.routines[0].cores, (1, 4))
        with mock.patch.object(orchestrator, "cpu_cores", return_value=self.CORES):
            steps = self.orchestrator._phase_steps(cpu)
        self.assertEqual([(step.core, step.cpus, step.seconds) for step in steps], [(1, (2,), 30), (4, (8,), 30)])
        with self.assertRaisesRegex(RuntimeError, "CPU Stress: Core cycling: this processor has no core 7"):
            self.plan({"cpu": 1}, {"cpu": [RoutineSelection(CORE_CYCLE, 1, cores=(1, 7))]})
        with self.assertRaisesRegex(RuntimeError, "CPU Stress: Core cycling: no core is selected"):
            self.plan({"cpu": 1}, {"cpu": [RoutineSelection(CORE_CYCLE, 1, cores=())]})

    def test_times_in_words(self) -> None:
        self.assertEqual([format_seconds(value) for value in (50, 60, 90, 720)], ["50 s", "1 min", "1 min 30 s", "12 min"])


class RoutineRunTest(OrchestratorTestCase):
    """A CPU phase of several runs, with a stand-in engine that fails on one core."""

    def setUp(self) -> None:
        super().setUp()
        engine = self.root / "fake_ycruncher.py"
        engine.write_text(FAKE_YCRUNCHER)
        base_command = self.orchestrator._ycruncher_base_command

        def stand_in(native_log: str) -> list[str]:
            # Python runs the stand-in in place of y-cruncher.exe, with the arguments it would get.
            return [sys.executable, "-u", str(engine), *base_command(native_log)[1:]]

        patcher = mock.patch.object(self.orchestrator, "_ycruncher_base_command", side_effect=stand_in)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.orchestrator.run_dir = self.orchestrator.logs_dir.parent
        self.test = TestDefinition(
            "cpu", "CPU Stress", 1, routines=(RoutineSelection("SFTv4", 1), RoutineSelection(CORE_CYCLE, 1))
        )
        self.orchestrator.planned_tests = [self.test]
        self.orchestrator.active_phase_index = 1

    def run_phase(self, steps: list[RoutineStep]) -> dict:
        with mock.patch.object(orchestrator, "plan_steps", return_value=steps), mock.patch.object(
            self.orchestrator, "_start_event_watcher", return_value=None
        ):
            return self.orchestrator._run_test(self.test)

    def test_a_failing_core_is_named_and_the_other_cores_still_run(self) -> None:
        steps = [
            RoutineStep("SFTv4", "SFTv4 on all cores", ("SFTv4",), 1),
            RoutineStep(CORE_CYCLE, "Core cycling: core 1 (CPU 2)", ("BKT", "SFTv4"), 1, (2,), 1),
            RoutineStep(CORE_CYCLE, "Core cycling: core 2 (CPU 4)", ("BKT", "SFTv4"), 1, (4,), 2),
            RoutineStep(CORE_CYCLE, "Core cycling: core 4 (CPU 8)", ("BKT", "SFTv4"), 1, (8,), 4),
        ]
        result = self.run_phase(steps)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["selected_routines"], "SFTv4 1 min, Core cycling 1 min")

        # y-cruncher exits with code 0 after a wrong result: its output is what tells.
        issues = self.orchestrator._phase_issues
        for line in ("Checksum Mismatch", "Error(s) encountered on logical core 4.", "Running BKT: Failed  Test Speed:  5.7 * 10^08  bits / sec"):
            self.assertIn(f"Engine output flagged issue (Core cycling: core 2 (CPU 4)): {line}", issues)
        self.assertEqual(issues[-1], "CPU Stress: errors while a single core was under load, on core 2 (CPU 4).")
        self.assertFalse(any("core 1" in issue or "core 4 (CPU 8)" in issue or "without finishing" in issue for issue in issues), issues)

        meta = json.loads((self.orchestrator.logs_dir / "engine_meta.json").read_text())[0]
        self.assertEqual(
            [(entry["title"], entry["status"], entry["runs_started"], entry["failed_cores"]) for entry in meta["routine_results"]],
            [("SFTv4", "PASSED", 1, []), ("Core cycling", "FAILED", 3, ["core 2 (CPU 4)"])],
        )
        self.assertEqual(meta["selected_routines"], "SFTv4 1 min, Core cycling 1 min")
        self.assertIn("... and 1 more runs, listed in the phase log", meta["command_line"])
        self.assertEqual(meta["engine_name"], sys.executable)
        self.assertEqual(meta["exit_code"], 0)

        log = (self.orchestrator.logs_dir / "cpu_stdout.log").read_text().splitlines()
        runs = [line for line in log if line.startswith("[APP] Run ")]
        self.assertEqual(len(runs), 4)  # the run after the failing core was still started
        self.assertRegex(runs[2], r"^\[APP\] Run 3 of 4: Core cycling: core 2 \(CPU 4\), BKT, SFTv4 for \d+ s$")
        self.assertEqual(sum(1 for line in log if line.startswith("[APP] $ ")), 4)
        # What y-cruncher prints about the machine is kept for the first run only.
        self.assertEqual(log.count("Hardware Features:"), 1)
        self.assertEqual(log.count("Allocating Memory..."), 4)
        self.assertIn("[APP]   Core cycling (3 s): FAILED on core 2 (CPU 4)", log)
        self.assertNotIn("  6   Stop on Error:      Enabled", log[log.index(runs[1]):])  # banner of later runs
        self.assertIn("[APP]   SFTv4 (1 s): passed", log)

        # y-cruncher starts its log file afresh on every run; the phase keeps one log with all of them.
        engine_log = Path(meta["native_engine_log_file_path"]).read_text()
        self.assertEqual(engine_log.count("===== Run "), 4)
        self.assertIn("===== Run 2 of 4: Core cycling: core 1 (CPU 2) =====", engine_log)
        self.assertFalse((self.orchestrator.logs_dir / "cpu_ycruncher_run.log").exists())
        self.assertFalse(self.orchestrator.state_path.exists())

    def test_all_runs_passing_is_a_pass_and_the_dashboard_hears_what_runs(self) -> None:
        steps = [
            RoutineStep(SINGLE_CORE, "Single core: core 0 (CPU 0)", ("BKT", "SFTv4"), 1, (0,), 0),
            RoutineStep(CORE_CYCLE, "Core cycling: core 1 (CPU 2)", ("BKT", "SFTv4"), 1, (2,), 1),
        ]
        result = self.run_phase(steps)
        self.assertEqual(result["status"], "PASSED")
        self.assertEqual(self.orchestrator._phase_issues, [])
        events = self.events()
        activities = [event["activity"] for event in events if event["type"] == orchestrator.EVENT_PHASE]
        self.assertEqual(sorted(set(activities)), ["Core cycling: core 1 (CPU 2)", "Single core: core 0 (CPU 0)"])
        remaining = [event["remaining_seconds"] for event in events if event["type"] == orchestrator.EVENT_PHASE]
        self.assertGreater(remaining[0], remaining[-1])
        statuses = [event["message"] for event in events if event["type"] == orchestrator.EVENT_STATUS]
        self.assertIn("CPU Stress: chosen routines: SFTv4 1 min, Core cycling 1 min", statuses)
        self.assertTrue(any(message.startswith("CPU Stress: run 2 of 2: Core cycling: core 1 (CPU 2)") for message in statuses))

    def test_a_run_that_dies_without_a_word_fails_its_core(self) -> None:
        # The worker was killed: code 0, no error line, and too late in a short turn to count as
        # having quit early. Only the missing "Test Finished" shows it.
        steps = [
            RoutineStep(CORE_CYCLE, "Core cycling: core 3 (CPU 6)", ("BKT", "SFTv4"), 1, (6,), 3),
            RoutineStep(CORE_CYCLE, "Core cycling: core 4 (CPU 8)", ("BKT", "SFTv4"), 1, (8,), 4),
        ]
        result = self.run_phase(steps)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(
            self.orchestrator._phase_issues,
            [
                "CPU Stress - Core cycling: core 3 (CPU 6): y-cruncher stopped without finishing its test: it crashed or was killed.",
                "CPU Stress: errors while a single core was under load, on core 3 (CPU 6).",
            ],
        )
        log = (self.orchestrator.logs_dir / "cpu_stdout.log").read_text().splitlines()
        self.assertIn("[STDERR] Killed", log)
        self.assertIn("[APP]   Core cycling (2 s): FAILED on core 3 (CPU 6)", log)

    def test_a_single_chosen_routine_is_reported_like_several(self) -> None:
        self.test.routines = (RoutineSelection(SINGLE_CORE, 1, core=2),)
        result = self.run_phase([RoutineStep(SINGLE_CORE, "Single core: core 2 (CPU 4)", ("BKT", "SFTv4"), 1, (4,), 2)])
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(self.orchestrator._phase_issues[-1], "CPU Stress: errors while a single core was under load, on core 2 (CPU 4).")
        log = (self.orchestrator.logs_dir / "cpu_stdout.log").read_text().splitlines()
        self.assertTrue(log[0].startswith("[APP] Run 1 of 1: Single core: core 2 (CPU 4), BKT, SFTv4 for "))
        self.assertIn("[APP]   Single core (1 s): FAILED on core 2 (CPU 4)", log)

    def test_automatic_phase_that_cycles_the_cores_names_a_failing_core_too(self) -> None:
        self.test.routines = ()
        steps = [
            RoutineStep(CORE_CYCLE, "Core cycling: core 1 (CPU 2)", ("BKT", "SFTv4"), 1, (2,), 1),
            RoutineStep(CORE_CYCLE, "Core cycling: core 2 (CPU 4)", ("BKT", "SFTv4"), 1, (4,), 2),
            RoutineStep("automatic", "All-core routines (BKT, SFTv4)", ("BKT", "SFTv4"), 2),
        ]
        result = self.run_phase(steps)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["selected_routines"], "")  # nothing was chosen: the certificate lists no routines
        self.assertEqual(self.orchestrator._phase_issues[-1], "CPU Stress: errors while a single core was under load, on core 2 (CPU 4).")
        log = (self.orchestrator.logs_dir / "cpu_stdout.log").read_text().splitlines()
        self.assertIn("[APP]   Core cycling (2 s): FAILED on core 2 (CPU 4)", log)
        self.assertIn("[APP]   All-core routines (2 s): passed", log)
        self.assertRegex(log[0], r"^\[APP\] Run 1 of 3: Core cycling: core 1 \(CPU 2\), BKT, SFTv4 for \d+ s$")
        self.assertTrue(any(line.startswith("[APP] Run 3 of 3: All-core routines (BKT, SFTv4), BKT, SFTv4 for ") for line in log))
        self.assertTrue(any("stress -D:1 -TL:2 -M:2g BKT SFTv4" in line for line in log if line.startswith("[APP] $ ")))

    def test_automatic_phase_is_one_run_without_run_notes(self) -> None:
        self.test.routines = ()
        result = self.run_phase([RoutineStep("automatic", "All-core routines (BKT)", ("BKT",), 1)])
        self.assertEqual(result["status"], "PASSED")
        self.assertEqual(result["selected_routines"], "")
        log = (self.orchestrator.logs_dir / "cpu_stdout.log").read_text()
        self.assertNotIn("[APP]", log)
        self.assertIn("Hardware Features:", log)
        meta = json.loads((self.orchestrator.logs_dir / "engine_meta.json").read_text())[0]
        self.assertIn("stress -D:1 -TL:1 -M:2g BKT", meta["command_line"])
        self.assertTrue(Path(meta["native_engine_log_file_path"]).read_text().startswith("engine log:"))


class RunOutputTest(OrchestratorTestCase):
    def test_later_runs_leave_out_the_banner_but_never_an_error(self) -> None:
        source = EngineOutput(step_index=2, label="Core cycling: core 2 (CPU 4)", skip_banner=True)
        log = self.root / "log.txt"
        with open(log, "w") as handle:
            for line in ("y-cruncher v0.8.7", "Hardware Features:", "Exception Encountered: ParseException", "Allocating Memory...", "Running BKT: Passed"):
                self.orchestrator._handle_engine_line(line, handle, "stdout", "cpu", source)
        self.assertEqual(log.read_text().splitlines(), ["Exception Encountered: ParseException", "Allocating Memory...", "Running BKT: Passed"])
        self.assertEqual(self.orchestrator._phase_failed_steps, {2})
        self.assertIn("(Core cycling: core 2 (CPU 4))", self.orchestrator._phase_issues[0])

    def test_the_end_of_a_run_is_noted(self) -> None:
        source = EngineOutput(step_index=0, label="BKT on all cores")
        with open(self.root / "log.txt", "w") as handle:
            self.orchestrator._handle_engine_line("Running BKT: Passed  Test Speed:  1 * 10^09  bits / sec", handle, "stdout", "cpu", source)
            self.assertFalse(source.finished)
            self.orchestrator._handle_engine_line("Test Finished. Waiting for threads to terminate...", handle, "stdout", "cpu", source)
        self.assertTrue(source.finished)
        self.assertEqual(self.orchestrator._phase_issues, [])

    def test_the_start_of_testing_is_noted_once(self) -> None:
        source = EngineOutput(step_index=0, label="VT3 on all cores")
        with open(self.root / "log.txt", "w") as handle:
            self.orchestrator._handle_engine_line("Allocating Memory...", handle, "stdout", "ram", source)
            self.assertIsNone(source.testing_since)
            self.orchestrator._handle_engine_line("Iteration: 0  Total Elapsed Time: 0.000 seconds  ( 0.000 minutes )", handle, "stdout", "ram", source)
            first = source.testing_since
            self.assertIsNotNone(first)
            self.orchestrator._handle_engine_line("Iteration: 0  Total Elapsed Time: 300.000 seconds", handle, "stdout", "ram", source)
        self.assertEqual(source.testing_since, first)


class StepCrashRecoveryTest(OrchestratorTestCase):
    def test_crash_names_the_run_that_was_under_way(self) -> None:
        self.orchestrator._write_state_file("cpu", datetime(2026, 12, 1, 15, 0), "Core cycling: core 5 (CPU 10)")
        state = json.loads(self.orchestrator.state_path.read_text())
        self.assertEqual(state["current_step"], "Core cycling: core 5 (CPU 10)")
        state["boot_time"] = 1764500000.0
        self.orchestrator.save_json(self.orchestrator.state_path, state)
        with mock.patch.object(orchestrator, "read_boot_time", return_value=1764590000.0):
            recovered = self.orchestrator.check_crash_recovery()
        self.assertEqual(recovered["current_step"], "Core cycling: core 5 (CPU 10)")
        summary = json.loads(Path(recovered["summary_path"]).read_text())
        self.assertIn("System crash detected during CPU Stress (Core cycling: core 5 (CPU 10)).", summary["issues"][0])


class UiHelpersTest(unittest.TestCase):
    def test_command_display_hides_log_paths(self) -> None:
        try:
            from ui import LogViewerModal
        except Exception as exc:  # no PySide6 on this machine
            self.skipTest(f"ui not importable: {exc}")
        text = " | ".join(
            subprocess.list2cmdline(command)
            for command in (
                [r"C:\e\y-cruncher.exe", "skip-warnings", r"logfile:C:\Users\a b\cpu.log", "stress", "-D:300"],
                [r"C:\e\y-cruncher.exe", r"logfile:C:\r\cpu.log", "config", r"C:\r\cpu_ycruncher_run.cfg"],
            )
        )
        shown = LogViewerModal._format_command(text)
        self.assertNotIn("logfile", shown)
        self.assertNotIn("a b", shown)
        self.assertIn("stress -D:300", shown)
        self.assertIn(r"config C:\r\cpu_ycruncher_run.cfg", shown)


if __name__ == "__main__":
    unittest.main()
