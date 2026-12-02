"""Routines of the CPU and RAM phases: the automatic schedule, chosen routines and the y-cruncher
runs they become, and the processor's cores read from what Windows reports about them."""

import struct
import unittest
from unittest import mock

import routines
from routines import (
    AUTOMATIC,
    CORE_CYCLE,
    CORE_SLICE_MAX_SECONDS,
    CORE_SLICE_MIN_SECONDS,
    ROUTINES,
    SINGLE_CORE,
    YCRUNCHER_RUN_ORDER,
    YCRUNCHER_SCHEDULES,
    RoutineSelection,
    RoutineStep,
    automatic_routines,
    check_selection,
    core_cycle_min_minutes,
    core_cycle_slices,
    default_custom_minutes,
    describe_selection,
    format_core_list,
    plan_steps,
    rotation_timing,
    select_ycruncher_tests,
    ycruncher_stress_config,
)
from sysinfo import CpuCore, CpuSet, cpu_cores, fastest_core, parse_cpu_set_information


def cpu_set_entry(number: int, core: int, group: int = 0, efficiency: int = 0, scheduling: int = 0, kind: int = 0) -> bytes:
    """One SYSTEM_CPU_SET_INFORMATION entry as GetSystemCpuSetInformation writes it (32 bytes)."""
    return struct.pack("<IIIHBBBBBBBxxxQ", 32, kind, 256 + number, group, number, core, 0, 0, efficiency, 0, scheduling, 0)


def six_cores() -> list[CpuCore]:
    return [CpuCore(index, (index * 2, index * 2 + 1)) for index in range(6)]


class AutomaticScheduleTest(unittest.TestCase):
    """The all-core schedule is what it was before routines could be chosen."""

    def test_short_phases_keep_the_most_valuable_tests(self) -> None:
        self.assertEqual(select_ycruncher_tests("cpu", 60), ("SFTv4",))
        self.assertEqual(select_ycruncher_tests("cpu", 3 * 60), ("BKT", "SFTv4", "VT3"))
        self.assertEqual(select_ycruncher_tests("cpu", 6 * 60), ("BKT", "SFTv4", "SNT", "SVT", "NTT63", "VT3"))
        self.assertEqual(select_ycruncher_tests("cpu", 90 * 60), ("BKT", "SFTv4", "SNT", "SVT", "NTT63", "VT3"))
        self.assertEqual(select_ycruncher_tests("ram", 60), ("VT3",))
        self.assertEqual(select_ycruncher_tests("ram", 3 * 60), ("VT3",))
        self.assertEqual(select_ycruncher_tests("ram", 4 * 60), ("FFTv4", "VT3"))
        self.assertEqual(select_ycruncher_tests("ram", 6 * 60), ("FFTv4", "NTT63", "VT3"))
        self.assertEqual(select_ycruncher_tests("psu", 2 * 60), ("SFTv4", "SNT"))

    def test_pick_is_ranked_and_run_order_is_y_crunchers(self) -> None:
        self.assertEqual(automatic_routines("cpu", 2 * 60), ("SFTv4", "BKT"))
        self.assertEqual(select_ycruncher_tests("cpu", 2 * 60), ("BKT", "SFTv4"))

    def test_automatic_phase_is_one_run_with_equal_turns_of_five_minutes_at_most(self) -> None:
        for minutes, per_test in ((1, 60), (6, 60), (10, 100), (30, 300), (31, 300), (120, 300)):
            with self.subTest(minutes=minutes):
                (step,) = plan_steps("cpu", minutes * 60, (), [])
                self.assertEqual(step.routine, AUTOMATIC)
                self.assertEqual(step.cpus, ())
                fitted = step.fitted(step.seconds)
                self.assertEqual((fitted.seconds, fitted.seconds_per_test), (minutes * 60, per_test))


class AutomaticCoreCyclingTest(unittest.TestCase):
    """A CPU phase with room for it also cycles the cores, ranked third."""

    def plan(self, minutes: int, cores: int) -> dict[str, int]:
        return routines.automatic_plan("cpu", minutes * 60, cores)

    def test_it_joins_once_every_core_gets_its_shortest_turn(self) -> None:
        self.assertEqual(list(self.plan(2, 6)), ["SFTv4", "BKT"])
        self.assertEqual(self.plan(3, 6), {"SFTv4": 60, "BKT": 60, CORE_CYCLE: 60})
        self.assertEqual(list(self.plan(5, 6)), ["SFTv4", "BKT", CORE_CYCLE, "VT3", "SNT"])
        self.assertEqual(list(self.plan(7, 6)), ["SFTv4", "BKT", CORE_CYCLE, "VT3", "SNT", "SVT", "NTT63"])
        # 16 cores need 160 seconds: too much for 4 minutes, which stay as they were.
        self.assertEqual(list(self.plan(4, 16)), ["SFTv4", "BKT", "VT3", "SNT"])
        self.assertEqual(self.plan(5, 16), {"SFTv4": 70, "BKT": 70, CORE_CYCLE: 160})
        self.assertEqual(self.plan(10, 16), {"SFTv4": 73, "BKT": 73, CORE_CYCLE: 160, "VT3": 73, "SNT": 73, "SVT": 73, "NTT63": 73})

    def test_long_phases_share_equally(self) -> None:
        plan = self.plan(30, 16)
        self.assertEqual(set(plan.values()), {257})
        self.assertEqual(len(plan), 7)

    def test_every_routine_keeps_its_shortest_useful_time(self) -> None:
        for cores in (2, 4, 6, 8, 12, 16, 24, 32, 64):
            for minutes in range(1, 121):
                plan = self.plan(minutes, cores)
                with self.subTest(cores=cores, minutes=minutes):
                    self.assertLessEqual(sum(plan.values()), minutes * 60)
                    self.assertGreater(sum(plan.values()), minutes * 60 - len(plan))
                    self.assertGreaterEqual(min(plan.values()), 60)
                    if CORE_CYCLE in plan:
                        self.assertGreaterEqual(plan[CORE_CYCLE], cores * CORE_SLICE_MIN_SECONDS)

    def test_not_without_cores_to_cycle_and_not_outside_the_cpu_phase(self) -> None:
        self.assertNotIn(CORE_CYCLE, self.plan(60, 0))
        self.assertNotIn(CORE_CYCLE, self.plan(60, 1))
        self.assertEqual(routines.automatic_plan("ram", 6 * 60, 16), {"VT3": 120, "FFTv4": 120, "NTT63": 120})
        self.assertEqual(routines.automatic_plan("psu", 3 * 60, 16), {"SFTv4": 60, "SNT": 60, "SVT": 60})

    def test_the_cores_are_cycled_first_then_the_all_core_tests_take_turns(self) -> None:
        steps = plan_steps("cpu", 10 * 60, (), six_cores())
        self.assertEqual([step.routine for step in steps], [CORE_CYCLE] * 6 + [AUTOMATIC])
        self.assertEqual([step.seconds for step in steps], [15, 15, 14, 14, 14, 14, 514])
        self.assertEqual(steps[0].label, "Core cycling: core 0 (CPU 0)")
        self.assertEqual(steps[-1].label, "All-core routines (BKT, SFTv4, SNT, SVT, N63, VT3)")
        self.assertEqual(steps[-1].fitted(514).seconds_per_test, 85)
        (only,) = plan_steps("cpu", 2 * 60, (), six_cores())
        self.assertEqual((only.routine, only.seconds), (AUTOMATIC, 120))


class CatalogTest(unittest.TestCase):
    def test_every_scheduled_test_is_a_routine_with_an_explanation(self) -> None:
        for phase in ("cpu", "ram"):
            keys = [routine.key for routine in ROUTINES[phase]]
            self.assertEqual(len(keys), len(set(keys)))
            all_core = tuple(routine.key for routine in ROUTINES[phase] if routine.load == routines.ALL_CORES)
            self.assertEqual(all_core, YCRUNCHER_SCHEDULES[phase])
            for routine in ROUTINES[phase]:
                with self.subTest(phase=phase, routine=routine.key):
                    self.assertTrue(routine.title and routine.summary)
                    self.assertIn("Tests the most:", routine.info)
                    self.assertTrue(set(routine.algorithms) <= set(YCRUNCHER_RUN_ORDER))

    def test_single_core_routines_are_cpu_only(self) -> None:
        self.assertEqual([routine.key for routine in ROUTINES["cpu"] if routine.load != routines.ALL_CORES], [CORE_CYCLE, SINGLE_CORE])
        self.assertTrue(all(routine.load == routines.ALL_CORES for routine in ROUTINES["ram"]))

    def test_the_list_is_in_the_order_of_the_automatic_ranking(self) -> None:
        keys = [routine.key for routine in ROUTINES["cpu"]]
        self.assertEqual(keys[:-1], list(routines.automatic_plan("cpu", 7 * 60, 6)))
        self.assertEqual(keys[-1], SINGLE_CORE)


class SelectionTest(unittest.TestCase):
    def test_custom_starts_from_the_automatic_pick(self) -> None:
        self.assertEqual(default_custom_minutes("cpu", 5), {"SFTv4": 1, "BKT": 1, "VT3": 1, "SNT": 1, "SVT": 1})
        self.assertEqual(default_custom_minutes("cpu", 10), {"SFTv4": 2, "BKT": 2, "VT3": 2, "SNT": 2, "SVT": 1, "NTT63": 1})
        self.assertEqual(default_custom_minutes("ram", 5), {"VT3": 3, "FFTv4": 2})
        for phase, minutes in (("cpu", 1), ("cpu", 7), ("cpu", 45), ("ram", 1), ("ram", 9)):
            self.assertEqual(sum(default_custom_minutes(phase, minutes).values()), minutes)
        # With the cores known, core cycling is part of the pick and keeps the minutes its cores need.
        self.assertEqual(default_custom_minutes("cpu", 5, 6), {"SFTv4": 1, "BKT": 1, CORE_CYCLE: 1, "VT3": 1, "SNT": 1})
        self.assertEqual(default_custom_minutes("cpu", 5, 16), {"SFTv4": 1, "BKT": 1, CORE_CYCLE: 3})
        for cores in (6, 8, 16, 32):
            for minutes in range(1, 61):
                chosen = default_custom_minutes("cpu", minutes, cores)
                check_selection("cpu", [RoutineSelection(key, share) for key, share in chosen.items()], cores)

    def test_what_cannot_run_is_said(self) -> None:
        cases = (
            ((), "no routine is selected"),
            ((RoutineSelection("FFTv4", 5),), "not a routine of this phase"),
            ((RoutineSelection("BKT", 0),), "greater than zero"),
            ((RoutineSelection("BKT", 1), RoutineSelection("BKT", 2)), "selected twice"),
            ((RoutineSelection(SINGLE_CORE, 5, core=8),), "no core 8"),
            ((RoutineSelection(CORE_CYCLE, 1),), "at least 2 min"),
        )
        for selections, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    check_selection("cpu", selections, 8)
        check_selection("cpu", (RoutineSelection("BKT", 1), RoutineSelection(SINGLE_CORE, 1, core=7), RoutineSelection(CORE_CYCLE, 2)), 8)
        with self.assertRaisesRegex(ValueError, "cores could not be read"):
            check_selection("cpu", (RoutineSelection(CORE_CYCLE, 5),), 0)

    def test_selection_in_words(self) -> None:
        chosen = (RoutineSelection("SFTv4", 5), RoutineSelection("NTT63", 2), RoutineSelection(CORE_CYCLE, 12))
        self.assertEqual(describe_selection("cpu", chosen), "SFTv4 5 min, N63 2 min, Core cycling 12 min")

    def test_ntt63_is_shown_under_the_name_y_cruncher_prints(self) -> None:
        (step,) = plan_steps("ram", 6 * 60, (), [])
        self.assertEqual(step.algorithms, ("FFTv4", "NTT63", "VT3"))  # what the command line takes
        self.assertEqual(step.label, "All-core routines (FFTv4, N63, VT3)")
        self.assertEqual(routines.find_routine("cpu", "NTT63").title, "N63")


class CoreCyclingTest(unittest.TestCase):
    def test_every_core_gets_an_equal_turn(self) -> None:
        self.assertEqual(core_cycle_slices(60, 6), [10] * 6)
        self.assertEqual(core_cycle_slices(305, 6), [51, 51, 51, 51, 51, 50])
        self.assertEqual(core_cycle_slices(3600, 6), [120] * 30)  # five passes of two minutes

    def test_turns_stay_within_their_limits(self) -> None:
        for cores in (1, 2, 6, 8, 16, 24, 64):
            for minutes in range(core_cycle_min_minutes(cores), 181, 7):
                slices = core_cycle_slices(minutes * 60, cores)
                with self.subTest(cores=cores, minutes=minutes):
                    self.assertEqual(sum(slices), minutes * 60)
                    self.assertEqual(len(slices) % cores, 0)
                    self.assertGreaterEqual(min(slices), CORE_SLICE_MIN_SECONDS)
                    self.assertLessEqual(max(slices), CORE_SLICE_MAX_SECONDS)

    def test_minimum_time(self) -> None:
        self.assertEqual([core_cycle_min_minutes(cores) for cores in (1, 6, 7, 16, 64)], [1, 1, 2, 3, 11])
        self.assertEqual([core_cycle_min_minutes(6, turn) for turn in (10, 20, 30, 120)], [1, 2, 3, 12])


class CoreTurnTest(unittest.TestCase):
    """The operator sets how long a core is loaded before the next one takes over."""

    def test_the_cores_are_gone_round_in_turns_of_that_length(self) -> None:
        self.assertEqual(core_cycle_slices(120, 6, 10), [10] * 12)  # 10 s each for 2 min: twice round 6 cores
        self.assertEqual(core_cycle_slices(60, 6, 10), [10] * 6)
        self.assertEqual(core_cycle_slices(300, 6, 20), [20] * 15)  # the last round stops when the time is up

    def test_time_left_over_is_a_last_shorter_turn_or_goes_to_the_last_turn(self) -> None:
        self.assertEqual(core_cycle_slices(180, 6, 25), [25] * 6 + [30])  # 5 s over: too short for a turn of its own
        self.assertEqual(core_cycle_slices(240, 6, 35), [35] * 6 + [30])
        for seconds in range(60, 1801, 60):
            for turn in (10, 13, 20, 25, 45, 60, 100):
                slices = core_cycle_slices(seconds, 6, turn)
                with self.subTest(seconds=seconds, turn=turn):
                    self.assertEqual(sum(slices), seconds)
                    self.assertGreaterEqual(min(slices), min(turn, seconds, CORE_SLICE_MIN_SECONDS))
                    self.assertLess(max(slices), turn + CORE_SLICE_MIN_SECONDS if seconds >= turn else seconds + 1)

    def test_every_core_must_get_a_turn(self) -> None:
        check_selection("cpu", (RoutineSelection(CORE_CYCLE, 2, turn_seconds=10),), 6)
        check_selection("cpu", (RoutineSelection(CORE_CYCLE, 2, turn_seconds=20),), 6)
        with self.assertRaisesRegex(ValueError, r"Core cycling needs at least 3 min on this processor \(6 cores, 30 seconds each\)"):
            check_selection("cpu", (RoutineSelection(CORE_CYCLE, 2, turn_seconds=30),), 6)
        with self.assertRaisesRegex(ValueError, "the time per core must be at least 10 seconds"):
            check_selection("cpu", (RoutineSelection(CORE_CYCLE, 5, turn_seconds=5),), 6)

    def test_runs_keep_their_set_time(self) -> None:
        steps = plan_steps("cpu", 0, (RoutineSelection(CORE_CYCLE, 2, turn_seconds=10),), six_cores())
        self.assertEqual(len(steps), 12)
        self.assertTrue(all(step.fixed and step.seconds == 10 for step in steps))
        self.assertEqual([step.core for step in steps], [0, 1, 2, 3, 4, 5] * 2)
        self.assertEqual((steps[0].label, steps[11].label), ("Core cycling: core 0 (CPU 0), pass 1 of 2", "Core cycling: core 5 (CPU 10), pass 2 of 2"))
        self.assertEqual((steps[0].fitted(10).seconds, steps[0].fitted(10).seconds_per_test), (10, 5))
        # A round that the time cuts short is still counted in the labels.
        steps = plan_steps("cpu", 0, (RoutineSelection(CORE_CYCLE, 5, turn_seconds=20),), six_cores())
        self.assertEqual((len(steps), steps[-1].label), (15, "Core cycling: core 2 (CPU 4), pass 3 of 3"))
        # Left to the app, the runs may be shortened to keep the phase on time.
        self.assertFalse(any(step.fixed for step in plan_steps("cpu", 0, (RoutineSelection(CORE_CYCLE, 2),), six_cores())))
        self.assertFalse(any(step.fixed for step in plan_steps("cpu", 600, (), six_cores())))

    def test_selection_in_words_names_the_turn(self) -> None:
        chosen = (RoutineSelection("BKT", 1), RoutineSelection(CORE_CYCLE, 2, turn_seconds=10))
        self.assertEqual(describe_selection("cpu", chosen), "BKT 1 min, Core cycling 2 min (10 s per core)")


class ChosenCoresTest(unittest.TestCase):
    """Core cycling limited to the cores the operator ticked."""

    def test_only_the_ticked_cores_are_gone_round(self) -> None:
        steps = plan_steps("cpu", 0, (RoutineSelection(CORE_CYCLE, 1, cores=(4, 1)),), six_cores())
        self.assertEqual([(step.core, step.cpus, step.seconds) for step in steps], [(1, (2,), 30), (4, (8,), 30)])
        self.assertEqual(steps[1].label, "Core cycling: core 4 (CPU 8)")  # still the processor's own numbering
        # With a time per core they take turns until the routine's time is up.
        steps = plan_steps("cpu", 0, (RoutineSelection(CORE_CYCLE, 2, turn_seconds=10, cores=(0, 5)),), six_cores())
        self.assertEqual([step.core for step in steps], [0, 5] * 6)
        self.assertEqual(steps[-1].label, "Core cycling: core 5 (CPU 10), pass 6 of 6")
        # One core is allowed: it is loaded for the whole time, in turns.
        steps = plan_steps("cpu", 0, (RoutineSelection(CORE_CYCLE, 3, cores=(2,)),), six_cores())
        self.assertEqual([(step.core, step.seconds) for step in steps], [(2, 90), (2, 90)])

    def test_the_shortest_time_follows_the_number_of_ticked_cores(self) -> None:
        check_selection("cpu", (RoutineSelection(CORE_CYCLE, 1, cores=(0, 1, 2)),), 64)  # 64 cores would need 11 min
        with self.assertRaisesRegex(ValueError, r"Core cycling needs at least 2 min for the selected cores \(8 cores, 10 seconds each\)"):
            check_selection("cpu", (RoutineSelection(CORE_CYCLE, 1, cores=tuple(range(8))),), 64)
        with self.assertRaisesRegex(ValueError, r"needs at least 2 min for the selected cores \(1 core, 90 seconds each\)"):
            check_selection("cpu", (RoutineSelection(CORE_CYCLE, 1, turn_seconds=90, cores=(3,)),), 6)

    def test_cores_that_cannot_be_cycled_are_refused(self) -> None:
        for cores, message in (((), "no core is selected"), ((1, 1), "a core is selected twice"), ((0, 6), "this processor has no core 6"), ((-1,), "no core -1")):
            with self.subTest(cores=cores):
                with self.assertRaisesRegex(ValueError, message):
                    check_selection("cpu", (RoutineSelection(CORE_CYCLE, 5, cores=cores),), 6)

    def test_core_numbers_in_few_characters(self) -> None:
        cases = (([0, 1, 2, 5], "0-2, 5"), ([3], "3"), ([0, 1], "0, 1"), ([5, 4, 3, 0], "0, 3-5"), (range(16), "0-15"), ([0, 2, 4], "0, 2, 4"), ([], ""))
        for cores, text in cases:
            self.assertEqual(format_core_list(list(cores)), text)

    def test_selection_in_words_names_the_cores(self) -> None:
        self.assertEqual(describe_selection("cpu", (RoutineSelection(CORE_CYCLE, 3, cores=(2,)),)), "Core cycling 3 min (core 2)")
        chosen = (RoutineSelection(CORE_CYCLE, 2, turn_seconds=10, cores=(5, 0, 1, 2)),)
        self.assertEqual(describe_selection("cpu", chosen), "Core cycling 2 min (cores 0-2, 5; 10 s per core)")


class PlanTest(unittest.TestCase):
    def test_chosen_routines_become_runs_in_their_order(self) -> None:
        chosen = (RoutineSelection("BKT", 7), RoutineSelection(SINGLE_CORE, 10, core=3), RoutineSelection(CORE_CYCLE, 1))
        steps = plan_steps("cpu", 0, chosen, six_cores())
        self.assertEqual([step.routine for step in steps], ["BKT", SINGLE_CORE] + [CORE_CYCLE] * 6)
        self.assertEqual(sum(step.seconds for step in steps), 18 * 60)
        self.assertEqual((steps[0].label, steps[0].algorithms, steps[0].cpus), ("BKT on all cores", ("BKT",), ()))
        # One hardware thread of the core, so the core runs alone and boosts the furthest.
        self.assertEqual((steps[1].label, steps[1].cpus, steps[1].core), ("Single core: core 3 (CPU 6)", (6,), 3))
        self.assertEqual(steps[1].algorithms, ("BKT", "SFTv4"))
        self.assertEqual([step.cpus for step in steps[2:]], [(0,), (2,), (4,), (6,), (8,), (10,)])
        self.assertEqual(steps[4].label, "Core cycling: core 2 (CPU 4)")

    def test_passes_are_numbered(self) -> None:
        steps = plan_steps("cpu", 0, (RoutineSelection(CORE_CYCLE, 8),), six_cores()[:2])
        self.assertEqual(len(steps), 4)
        self.assertEqual(steps[0].label, "Core cycling: core 0 (CPU 0), pass 1 of 2")
        self.assertEqual(steps[3].label, "Core cycling: core 1 (CPU 2), pass 2 of 2")

    def test_single_core_defaults_to_the_fastest_core(self) -> None:
        cores = [CpuCore(0, (0, 1), 166), CpuCore(1, (2, 3), 191), CpuCore(2, (4, 5), 186)]
        (step,) = plan_steps("cpu", 0, (RoutineSelection(SINGLE_CORE, 5),), cores)
        self.assertEqual((step.core, step.cpus), (1, (2,)))

    def test_ram_routines_are_all_core_runs(self) -> None:
        steps = plan_steps("ram", 0, (RoutineSelection("VT3", 10), RoutineSelection("FFTv4", 5)), [])
        self.assertEqual([(step.label, step.seconds) for step in steps], [("VT3 on all cores", 600), ("FFTv4 on all cores", 300)])

    def test_a_selection_that_cannot_run_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "at least 2 min"):
            plan_steps("cpu", 0, (RoutineSelection(CORE_CYCLE, 1),), [CpuCore(index, (index,)) for index in range(8)])


class TimingTest(unittest.TestCase):
    """y-cruncher finishes the test it is in before it looks at the time limit."""

    def test_a_core_alternates_its_tests_in_whole_turns(self) -> None:
        self.assertEqual(rotation_timing(10, 2, 60), (5, 10))
        self.assertEqual(rotation_timing(120, 2, 60), (60, 120))
        self.assertEqual(rotation_timing(600, 2, 60), (60, 600))
        self.assertEqual(rotation_timing(9, 2, 60), (5, 10))
        self.assertEqual(rotation_timing(8, 2, 60), (4, 8))
        self.assertEqual(rotation_timing(1, 2, 60), (1, 2))

    def test_fitted_run_on_one_core_ends_on_a_whole_turn(self) -> None:
        step = RoutineStep(CORE_CYCLE, "Core cycling: core 0 (CPU 0)", ("BKT", "SFTv4"), 51, (0,), 0)
        fitted = step.fitted(51)
        self.assertEqual((fitted.seconds, fitted.seconds_per_test), (52, 26))
        self.assertEqual(fitted.seconds % (fitted.seconds_per_test * 2), 0)

    def test_fitted_all_core_run_covers_its_time_in_equal_turns(self) -> None:
        step = RoutineStep("SFTv4", "SFTv4 on all cores", ("SFTv4",), 420)
        self.assertEqual((step.fitted(420).seconds, step.fitted(420).seconds_per_test), (420, 210))
        self.assertEqual(step.fitted(300).seconds_per_test, 300)
        self.assertEqual(step.fitted(413).seconds_per_test, 207)  # two turns that add up to just over the time


class ConfigFileTest(unittest.TestCase):
    def test_stress_config_names_the_cores(self) -> None:
        text = ycruncher_stress_config((6,), ("BKT", "SFTv4"), 5, 10, 64 * 1024 ** 2)
        self.assertIn('Action : "StressTest"', text)
        self.assertIn("LogicalCores : [6]", text)
        self.assertIn("SecondsPerTest : 5", text)
        self.assertIn("SecondsTotal : 10", text)
        self.assertIn("StopOnError : true", text)
        self.assertIn('Tests : ["BKT" "SFTv4"]', text)
        self.assertIn("TotalMemory : 67108864", text)
        self.assertIn("LogicalCores : [0 1]", ycruncher_stress_config((0, 1), ("BKT",), 1, 1, 1))


class CpuCoresTest(unittest.TestCase):
    def test_entries_are_read_from_windows_buffer(self) -> None:
        raw = cpu_set_entry(0, 0, efficiency=1, scheduling=3) + cpu_set_entry(1, 0, efficiency=1, scheduling=3) + cpu_set_entry(2, 2)
        self.assertEqual(
            parse_cpu_set_information(raw),
            [CpuSet(0, 0, 0, 1, 3), CpuSet(0, 1, 0, 1, 3), CpuSet(0, 2, 2, 0, 0)],
        )
        # Entries of another type are skipped by their size; a broken size ends the list.
        self.assertEqual(parse_cpu_set_information(cpu_set_entry(5, 5, kind=1) + cpu_set_entry(6, 6)), [CpuSet(0, 6, 6, 0, 0)])
        self.assertEqual(parse_cpu_set_information(struct.pack("<II", 0, 0) + cpu_set_entry(1, 1)), [])
        self.assertEqual(parse_cpu_set_information(b""), [])

    def test_the_threads_of_a_core_side_by_side(self) -> None:
        sets = [CpuSet(0, cpu, cpu - cpu % 2, 0, 0) for cpu in range(8)]
        cores = cpu_cores(sets, allowed=range(8))
        self.assertEqual([core.cpus for core in cores], [(0, 1), (2, 3), (4, 5), (6, 7)])
        self.assertEqual([core.index for core in cores], [0, 1, 2, 3])
        self.assertEqual(cores[3].label, "core 3 (CPU 6)")

    def test_fastest_core_follows_windows_favoured_cores(self) -> None:
        # Favoured cores (Intel Turbo Boost Max 3.0, AMD preferred cores) get a higher scheduling class.
        scheduling = {0: 4, 2: 7, 4: 6, 6: 3}
        sets = [CpuSet(0, cpu, cpu - cpu % 2, 0, scheduling[cpu - cpu % 2]) for cpu in range(8)]
        cores = cpu_cores(sets, allowed=range(8))
        self.assertEqual([core.performance for core in cores], [5, 8, 7, 4])
        self.assertEqual(fastest_core(cores).index, 1)

    def test_hybrid_processor_ranks_performance_cores_first(self) -> None:
        # Two performance cores with two threads each (one favoured), then four efficiency cores.
        sets = [
            CpuSet(0, 0, 0, 1, 2), CpuSet(0, 1, 0, 1, 2),
            CpuSet(0, 2, 2, 1, 3), CpuSet(0, 3, 2, 1, 3),
            *(CpuSet(0, cpu, cpu, 0, 9) for cpu in range(4, 8)),
        ]
        cores = cpu_cores(sets, allowed=range(8))
        self.assertEqual([core.cpus for core in cores], [(0, 1), (2, 3), (4,), (5,), (6,), (7,)])
        self.assertEqual(fastest_core(cores).cpus, (2, 3))

    def test_equal_cores_default_to_the_first(self) -> None:
        cores = cpu_cores([CpuSet(0, cpu, cpu, 0, 0) for cpu in range(4)], allowed=range(4))
        self.assertEqual([core.performance for core in cores], [0, 0, 0, 0])
        self.assertEqual(fastest_core(cores).index, 0)
        self.assertIsNone(fastest_core([]))

    def test_only_cores_the_app_may_use_are_listed(self) -> None:
        sets = [CpuSet(0, cpu, cpu - cpu % 2, 0, 0) for cpu in range(8)]
        cores = cpu_cores(sets, allowed=[2, 3, 5])
        self.assertEqual([core.cpus for core in cores], [(2, 3), (5,)])

    def test_processor_groups_number_the_cpus_on(self) -> None:
        # A machine with more than 64 logical processors: the second group's CPUs come after the first's.
        sets = [CpuSet(group, number, number, 0, 0) for group in (0, 1) for number in range(2)]
        with mock.patch("sysinfo._group_offsets", return_value={0: 0, 1: 64}):
            cores = cpu_cores(sets, allowed=None)
        self.assertEqual([core.cpus for core in cores], [(0,), (1,), (64,), (65,)])

    def test_without_windows_information_every_cpu_is_a_core(self) -> None:
        cores = cpu_cores([], allowed=range(3))
        self.assertEqual([core.cpus for core in cores], [(0,), (1,), (2,)])

    def test_this_machine(self) -> None:
        # Whatever this machine is, it has a core, and every logical CPU belongs to one core only.
        cores = cpu_cores()
        self.assertGreaterEqual(len(cores), 1)
        cpus = [cpu for core in cores for cpu in core.cpus]
        self.assertEqual(len(cpus), len(set(cpus)))
        self.assertIsNotNone(fastest_core(cores))


if __name__ == "__main__":
    unittest.main()
