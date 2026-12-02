"""CPU and RAM test routines: what each one is and tests, the automatic schedule that fits them to
a phase's time, and the y-cruncher runs ("steps") a phase is made of.

A phase runs its routines either automatically (the most valuable ones that fit its time) or as
the operator chose them, each for its own time, one y-cruncher run after the other. The
single-core and core-cycling routines load one core at a time, which the all-core routines never
do: only then does a core reach its highest boost clock and voltage.

An automatic phase is one y-cruncher run that rotates its all-core tests. A CPU phase with room
for it starts with core cycling, a run per core, while the processor is still cool and its cores
boost the highest.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from sysinfo import CpuCore, fastest_core

ALL_CORES = "all_cores"
SINGLE_CORE = "single_core"
CORE_CYCLE = "core_cycle"
# The routine key, and the name, of the run of an automatic phase that rotates its all-core tests.
AUTOMATIC = "automatic"
AUTOMATIC_TITLE = "All-core routines"

# y-cruncher stress schedules, ranked by how much each test contributes. Short phases keep only the
# top-ranked tests so each one still gets YCRUNCHER_MIN_SLICE_SECONDS (see select_ycruncher_tests).
YCRUNCHER_SCHEDULES: dict[str, tuple[str, ...]] = {
    # Core/voltage stability:
    # SFTv4      in-cache FFT, maximum heat and power; catches the most core instability
    # BKT        light scalar work at peak boost clocks, where undervolts / Curve Optimizer fail
    # VT3        larger working set, vector float
    # SNT, SVT   more in-cache maximum-power work with different instruction mixes
    # NTT63      larger working set, vector integer
    # Switching between tests also produces load transients that expose weak voltage regulation.
    "cpu": ("SFTv4", "BKT", "VT3", "SNT", "SVT", "NTT63"),
    # Memory/IMC stability: VT3 comes first because it fills the whole -M allocation, so even a short
    # phase reaches every gigabyte under test. FFTv4 is the most sensitive to unstable RAM timings,
    # memory-controller and fabric settings, but floating-point precision caps its working set at a
    # few GB whatever -M is (about 2 GB measured with -M:11571m); NTT63 adds another access pattern.
    "ram": ("VT3", "FFTv4", "NTT63"),
    # Maximum sustained CPU power alongside FurMark: in-cache tests only, no memory stalls.
    "psu": ("SFTv4", "SNT", "SVT"),
}
# Each test needs several verified iterations (and some heat soak) to be worth running; large-memory
# RAM iterations take much longer than in-cache CPU ones.
YCRUNCHER_MIN_SLICE_SECONDS = {"cpu": 60, "ram": 120, "psu": 60}
# Where core cycling stands among the CPU tests above in the automatic schedule: after the two
# most valuable all-core ones (maximum power, highest all-core clock) and before the rest, which
# vary those two. What it finds, a core that fails at its own boost peak, no all-core test can.
# It takes part when the phase has room for every core's shortest turn.
CORE_CYCLE_RANK = 2
# The order y-cruncher itself runs enabled tests in; used to list the selected tests in run order.
YCRUNCHER_RUN_ORDER = ("BKT", "BBP", "SFTv4", "SNT", "SVT", "FFTv4", "NTT63", "VT3")
# The longest turn one test gets before y-cruncher moves to the next.
YCRUNCHER_PER_TEST_SECONDS = 300

# y-cruncher takes NTT63 on its command line and calls the test N63 in its output and its own menu;
# the app shows the operator the name the logs use.
TEST_DISPLAY_NAMES = {"NTT63": "N63"}

# What runs on a core that is loaded alone: BKT holds the highest clock, SFTv4 draws the most power.
PER_CORE_ALGORITHMS = ("BKT", "SFTv4")
# On one core the two take turns of at most this long, so both clock and power peaks keep coming.
PER_CORE_TEST_SECONDS = 60
# These tests need well under a megabyte per thread.
PER_CORE_MEMORY_BYTES = 64 * 1024 ** 2
# Core cycling: a core's turn is never shorter than the minimum (both tests need a few verified
# iterations each). Left to the app, the time is divided by the cores and a turn is never longer
# than the maximum; with more time the cores are visited again. The operator can set the turn
# instead (RoutineSelection.turn_seconds), for quick switches from core to core.
CORE_SLICE_MIN_SECONDS = 10
CORE_SLICE_MAX_SECONDS = 120


@dataclass(frozen=True)
class Routine:
    key: str
    title: str
    summary: str  # one line for the list: the load, then what it tests the most
    info: str  # the "i" popup
    algorithms: tuple[str, ...]  # y-cruncher tests it runs
    load: str = ALL_CORES


@dataclass(frozen=True)
class RoutineSelection:
    """One routine the operator switched on, with its time."""

    key: str
    minutes: int
    core: int | None = None  # single-core routine: the core to load; None = the fastest one
    # Core cycling: how long a core is loaded before the next one takes over; None = the routine's
    # time divided by the cores.
    turn_seconds: int | None = None
    # Core cycling: the cores to go round, as CpuCore.index values; None = all of them.
    cores: tuple[int, ...] | None = None


@dataclass(frozen=True)
class RoutineStep:
    """One y-cruncher run within a phase."""

    routine: str  # Routine.key, or AUTOMATIC
    label: str
    algorithms: tuple[str, ...]
    seconds: int
    cpus: tuple[int, ...] = ()  # logical CPUs to load; empty = all of them
    core: int | None = None  # CpuCore.index when one core is loaded
    # The operator set this run's time (a core's turn): it is never shortened to make up for runs
    # that finished late, the phase ends later instead.
    fixed: bool = False
    seconds_per_test: int = 0  # one test's turn; set by fitted()

    def fitted(self, available: int) -> "RoutineStep":
        """This step timed for the seconds left in its window.

        y-cruncher finishes the test it is in before it looks at the time limit, so a run only ends
        on time when it is a whole number of equal turns. A run on one core is set to the nearest
        such time (a second or two off at most); an all-core run gets turns that add up to the time
        or just over it.
        """
        count = max(1, len(self.algorithms))
        if self.routine == AUTOMATIC:
            # Unchanged from before routines could be chosen: equal turns, five minutes at most.
            return replace(self, seconds=available, seconds_per_test=max(1, min(YCRUNCHER_PER_TEST_SECONDS, available // count)))
        if self.cpus:
            per_test, total = rotation_timing(available, count, PER_CORE_TEST_SECONDS)
            return replace(self, seconds=total, seconds_per_test=per_test)
        turns = count * max(1, math.ceil(available / (count * YCRUNCHER_PER_TEST_SECONDS)))
        return replace(self, seconds=available, seconds_per_test=max(1, math.ceil(available / turns)))


# In the order the automatic schedule ranks them (Single core, which it never runs, last). That is
# the order the app lists them in, and the order chosen routines run in.
ROUTINES: dict[str, tuple[Routine, ...]] = {
    "cpu": (
        Routine(
            "SFTv4",
            "SFTv4",
            "In-cache vector maths · maximum heat and power",
            "Runs y-cruncher's small FFT on every core at once: vector floating-point maths (AVX2 or AVX-512) "
            "on data that stays inside the CPU cache.\n\n"
            "Tests the most: core voltage under the heaviest load. It draws the most power and makes the most "
            "heat of all the routines, so it is the first to expose a core voltage that is set too low and "
            "cooling that cannot keep up.\n\n"
            "A fault shows as a wrong result, usually within the first minutes, as a thermal stop or as a crash.",
            ("SFTv4",),
        ),
        Routine(
            "BKT",
            "BKT",
            "Light scalar maths · highest all-core clocks",
            "Runs integer multiplication (basecase, Karatsuba and Toom-Cook) on every core with only a few "
            "kilobytes of data per thread. The load is light, so the cores stay cooler and hold much higher "
            "clocks than under vector load.\n\n"
            "Tests the most: stability at high clock speed. This is where an undervolt or a Curve Optimizer "
            "offset fails that is still fine under heavy load.\n\n"
            "All cores are busy, so none reaches its single-core peak; the Core cycling and Single core "
            "routines cover that.",
            ("BKT",),
        ),
        Routine(
            CORE_CYCLE,
            "Core cycling",
            "Each core loaded in turn, the rest idle · per-core boost and Curve Optimizer",
            "Loads one core at a time and moves through all of them, with BKT and SFTv4 on each. The time is "
            "shared equally between the cores in turns of at most 2 minutes; with more time the cores are "
            "visited again. Per core sets the length of a turn instead, for example 10 seconds for quick "
            "switches: the cores are then gone round until the routine's time is up. Cores limits the "
            "routine to the cores ticked there.\n\n"
            "Tests the most: every core at its own boost peak, and the load jumping from core to core. It "
            "finds the one core whose Curve Optimizer or undervolt offset is too aggressive, which all-core "
            "tests usually miss.\n\n"
            "A failing core is named in the log and in the result. Needs at least 10 seconds per core; "
            "Automatic runs it first, while the processor is cool and boosts the highest, when the phase "
            "has room for that.",
            PER_CORE_ALGORITHMS,
            CORE_CYCLE,
        ),
        Routine(
            "VT3",
            "VT3",
            "Vector maths on larger data · cores, cache and memory together",
            "Runs y-cruncher's vector transform (floating point) on every core with data too large for the "
            "cache, so the cores, the caches and the memory work together.\n\n"
            "Tests the most: the CPU with memory traffic at the same time. It catches instability the "
            "in-cache routines miss, such as cache errors and a memory controller that is marginal while the "
            "cores are loaded.",
            ("VT3",),
        ),
        Routine(
            "SNT",
            "SNT",
            "In-cache vector integer maths · integer units at full power",
            "Runs a small number-theoretic transform on every core: vector integer maths on small data.\n\n"
            "Tests the most: the integer side of the vector units at full power. It loads different circuits "
            "than the floating-point routines, so it catches cores that pass SFTv4 and still miscalculate.",
            ("SNT",),
        ),
        Routine(
            "SVT",
            "SVT",
            "In-cache vector maths, second algorithm · full power, another instruction mix",
            "Runs a small vector transform on every core: floating-point maths on small data like SFTv4, "
            "with a different mix of instructions.\n\n"
            "Tests the most: core voltage at full power under a second load pattern. A marginal core often "
            "fails one in-cache algorithm and passes another, so it adds coverage beyond SFTv4.",
            ("SVT",),
        ),
        Routine(
            "NTT63",
            "N63",
            "Vector integer maths on larger data · integer units with memory traffic",
            "Runs the classic number-theoretic transform on every core with data too large for the cache: "
            "vector integer maths with steady memory traffic.\n\n"
            "Tests the most: the integer units together with the caches and the memory. It is the "
            "counterpart to VT3 for integer work.",
            ("NTT63",),
        ),
        Routine(
            SINGLE_CORE,
            "Single core",
            "One core loaded, the rest idle · peak boost of that core",
            "Loads a single core while every other core idles, with BKT (light, highest clock) and SFTv4 "
            "(heavy, highest power) taking turns of up to a minute.\n\n"
            "Tests the most: the top of the boost range. With one core busy the CPU raises it to its highest "
            "clock and voltage, a point all-core load never reaches. This is where a per-core Curve "
            "Optimizer or undervolt offset fails first.\n\n"
            "Core: Auto picks the core the processor ranks as its fastest. Choose a core to keep one "
            "suspect core under load for the whole time.",
            PER_CORE_ALGORITHMS,
            SINGLE_CORE,
        ),
    ),
    "ram": (
        Routine(
            "VT3",
            "VT3",
            "Fills all the memory under test · faults anywhere in the range",
            "Runs y-cruncher's vector transform with all the memory chosen for the phase, so every gigabyte "
            "under test is written and read back.\n\n"
            "Tests the most: the whole memory range. It finds a bad region and a module that is unstable at "
            "its XMP/EXPO settings, wherever in the range the fault sits.",
            ("VT3",),
        ),
        Routine(
            "FFTv4",
            "FFTv4",
            "Heaviest memory traffic on a few GB · timings and memory controller",
            "Runs y-cruncher's large FFT, the routine most sensitive to memory errors. Its working set stops "
            "at a few gigabytes whatever the phase's memory size is.\n\n"
            "Tests the most: memory timings, the memory controller and its voltages (XMP/EXPO, SoC voltage, "
            "fabric settings). It is usually the first to fail on unstable memory settings, but it does not "
            "reach all the memory: keep VT3 selected for that.",
            ("FFTv4",),
        ),
        Routine(
            "NTT63",
            "N63",
            "Integer transform across large memory · a different access pattern",
            "Runs the classic number-theoretic transform with large data: vector integer maths with a memory "
            "access pattern unlike VT3's and FFTv4's.\n\n"
            "Tests the most: memory and memory controller under a third access pattern, for errors the other "
            "two routines do not provoke.",
            ("NTT63",),
        ),
    ),
}


def test_names(algorithms: tuple[str, ...]) -> str:
    """y-cruncher tests as the operator reads them in the logs, e.g. "BKT, SFTv4, N63"."""
    return ", ".join(TEST_DISPLAY_NAMES.get(algorithm, algorithm) for algorithm in algorithms)


def format_core_list(indexes: tuple[int, ...] | list[int]) -> str:
    """Core numbers in few characters: [0, 1, 2, 5] -> "0-2, 5"."""
    parts: list[str] = []
    ordered = sorted(set(indexes))
    start = 0
    for position in range(1, len(ordered) + 1):
        if position == len(ordered) or ordered[position] != ordered[position - 1] + 1:
            first, last = ordered[start], ordered[position - 1]
            parts.append(str(first) if first == last else f"{first}-{last}" if last > first + 1 else f"{first}, {last}")
            start = position
    return ", ".join(parts)


def find_routine(test_key: str, key: str) -> Routine | None:
    return next((routine for routine in ROUTINES.get(test_key, ()) if routine.key == key), None)


def select_ycruncher_tests(test_key: str, duration_seconds: float) -> tuple[str, ...]:
    """Highest-ranked y-cruncher tests that fit a run of this length at the minimum slice each, in
    y-cruncher's run order."""
    return tuple(sorted(automatic_plan(test_key, duration_seconds), key=YCRUNCHER_RUN_ORDER.index))


def automatic_plan(test_key: str, duration_seconds: float, core_count: int = 0) -> dict[str, int]:
    """What the automatic schedule runs in a phase of this length: routine key -> seconds, most
    valuable first.

    Routines are taken in ranking order while each still gets its shortest useful time, and then
    share the phase equally. `core_count` puts core cycling into a CPU phase's ranking: it needs
    CORE_SLICE_MIN_SECONDS per core, is left out of a phase too short for that, and gets more than
    an equal share where the equal share would not go round the cores.
    """
    slice_seconds = YCRUNCHER_MIN_SLICE_SECONDS[test_key]
    ranked = list(YCRUNCHER_SCHEDULES[test_key])
    cycle_minimum = 0
    if test_key == "cpu" and core_count >= 2:
        ranked.insert(CORE_CYCLE_RANK, CORE_CYCLE)
        cycle_minimum = max(slice_seconds, core_count * CORE_SLICE_MIN_SECONDS)

    picked: list[str] = []
    left = duration_seconds
    for key in ranked:
        needed = cycle_minimum if key == CORE_CYCLE else slice_seconds
        if needed <= left:
            picked.append(key)
            left -= needed
        elif key != CORE_CYCLE:
            break
    if not picked:
        picked = [ranked[0]]  # shorter than one slice: the most valuable test, alone

    total = int(duration_seconds)
    cycle_seconds = max(int(round(total / len(picked))), cycle_minimum) if CORE_CYCLE in picked else 0
    others = len(picked) - (1 if cycle_seconds else 0)
    return {key: cycle_seconds if key == CORE_CYCLE else (total - cycle_seconds) // others for key in picked}


def automatic_routines(test_key: str, duration_seconds: float, core_count: int = 0) -> tuple[str, ...]:
    """The routines the automatic schedule runs in a phase of this length, most valuable first."""
    return tuple(automatic_plan(test_key, duration_seconds, core_count))


def default_custom_minutes(test_key: str, minutes: int, core_count: int = 0) -> dict[str, int]:
    """Where a custom selection starts: the automatic pick, with the phase's minutes shared out whole."""
    picked = automatic_routines(test_key, minutes * 60, core_count)
    cycle_minutes = core_cycle_min_minutes(core_count) if CORE_CYCLE in picked else 0
    others = [key for key in picked if key != CORE_CYCLE]
    # Core cycling keeps the whole minutes its cores need; the others share what is left, a minute at least.
    base, extra = divmod(max(minutes - cycle_minutes, len(others)), len(others))
    shares = {key: base + (1 if index < extra else 0) for index, key in enumerate(others)}
    if cycle_minutes:
        shares[CORE_CYCLE] = max(cycle_minutes, base)
    return {key: shares[key] for key in picked}


def core_cycle_min_minutes(core_count: int, turn_seconds: int | None = None) -> int:
    """The shortest core cycling that gives every core one turn."""
    return max(1, math.ceil(core_count * (turn_seconds or CORE_SLICE_MIN_SECONDS) / 60))


def core_cycle_slices(seconds: int, core_count: int, turn_seconds: int | None = None) -> list[int]:
    """Seconds for each turn of a core-cycling routine: turn i loads core i % core_count.

    Without `turn_seconds` the time is divided equally: whole rounds of the cores, turns of
    CORE_SLICE_MAX_SECONDS at most. With it every turn is that long and the cores are gone round
    until the time is up, so the last round can stop part-way; what is left over at the end is a
    last shorter turn, or is added to the last turn when it is too short for one.
    """
    if not turn_seconds:
        passes = max(1, math.ceil(seconds / (core_count * CORE_SLICE_MAX_SECONDS)))
        turns = passes * core_count
        base, extra = divmod(seconds, turns)
        return [base + (1 if turn < extra else 0) for turn in range(turns)]
    slices = [turn_seconds] * (seconds // turn_seconds)
    left = seconds - sum(slices)
    if left >= CORE_SLICE_MIN_SECONDS or not slices:
        slices.append(left)
    elif left > 0:
        slices[-1] += left
    return slices


def check_selection(test_key: str, selections: tuple[RoutineSelection, ...] | list[RoutineSelection], core_count: int) -> None:
    """Raise ValueError, worded for the operator, when a custom selection cannot run."""
    if not selections:
        raise ValueError("no routine is selected")
    seen: set[str] = set()
    for selection in selections:
        routine = find_routine(test_key, selection.key)
        if routine is None:
            raise ValueError(f"'{selection.key}' is not a routine of this phase")
        if selection.key in seen:
            raise ValueError(f"{routine.title} is selected twice")
        seen.add(selection.key)
        if selection.minutes <= 0:
            raise ValueError(f"{routine.title} needs a whole number of minutes greater than zero")
        if routine.load == ALL_CORES:
            continue
        if core_count < 1:
            raise ValueError(f"{routine.title} cannot run: the processor's cores could not be read")
        if routine.load == SINGLE_CORE and selection.core is not None and not 0 <= selection.core < core_count:
            raise ValueError(f"{routine.title}: this processor has no core {selection.core}")
        if routine.load != CORE_CYCLE:
            continue
        cycled = core_count
        if selection.cores is not None:
            if not selection.cores:
                raise ValueError(f"{routine.title}: no core is selected")
            if len(set(selection.cores)) != len(selection.cores):
                raise ValueError(f"{routine.title}: a core is selected twice")
            missing = [index for index in selection.cores if not 0 <= index < core_count]
            if missing:
                raise ValueError(f"{routine.title}: this processor has no core {missing[0]}")
            cycled = len(selection.cores)
        turn = selection.turn_seconds
        if turn is not None and turn < CORE_SLICE_MIN_SECONDS:
            raise ValueError(f"{routine.title}: the time per core must be at least {CORE_SLICE_MIN_SECONDS} seconds")
        if selection.minutes * 60 < cycled * (turn or CORE_SLICE_MIN_SECONDS):
            where = "on this processor" if selection.cores is None else "for the selected cores"
            raise ValueError(
                f"{routine.title} needs at least {core_cycle_min_minutes(cycled, turn)} min {where} "
                f"({cycled} core{'s' if cycled != 1 else ''}, {turn or CORE_SLICE_MIN_SECONDS} seconds each)"
            )


def plan_steps(test_key: str, seconds: int, selections: tuple[RoutineSelection, ...] | list[RoutineSelection], cores: list[CpuCore]) -> list[RoutineStep]:
    """The y-cruncher runs a CPU or RAM phase is made of.

    Without a selection that is the automatic schedule: one run that rotates the all-core tests,
    after core cycling where a CPU phase has room for it (`cores` given). With a selection, every
    all-core routine is a run of its own, the single-core routine one run on its core, and core
    cycling one run per core and turn.
    """
    if not selections:
        plan = automatic_plan(test_key, seconds, len(cores))
        cycle_seconds = plan.pop(CORE_CYCLE, 0)
        algorithms = tuple(sorted(plan, key=YCRUNCHER_RUN_ORDER.index))
        steps = _core_cycle_steps(test_key, cycle_seconds, cores) if cycle_seconds else []
        steps.append(RoutineStep(AUTOMATIC, f"{AUTOMATIC_TITLE} ({test_names(algorithms)})", algorithms, seconds - cycle_seconds))
        return steps

    check_selection(test_key, selections, len(cores))
    steps = []
    for selection in selections:
        routine = find_routine(test_key, selection.key)
        assert routine is not None  # checked above
        routine_seconds = selection.minutes * 60
        if routine.load == ALL_CORES:
            steps.append(RoutineStep(routine.key, f"{routine.title} on all cores", routine.algorithms, routine_seconds))
        elif routine.load == SINGLE_CORE:
            core = cores[selection.core] if selection.core is not None else fastest_core(cores)
            assert core is not None
            steps.append(
                RoutineStep(routine.key, f"{routine.title}: {core.label}", routine.algorithms, routine_seconds, core.cpus[:1], core.index)
            )
        else:
            cycled = cores if selection.cores is None else [cores[index] for index in sorted(selection.cores)]
            steps.extend(_core_cycle_steps(test_key, routine_seconds, cycled, selection.turn_seconds))
    return steps


def _core_cycle_steps(test_key: str, seconds: int, cores: list[CpuCore], turn_seconds: int | None = None) -> list[RoutineStep]:
    """Core cycling for `seconds`: one run per core and turn."""
    routine = find_routine(test_key, CORE_CYCLE)
    assert routine is not None
    slices = core_cycle_slices(seconds, len(cores), turn_seconds)
    passes = math.ceil(len(slices) / len(cores))
    steps = []
    for turn, slice_seconds in enumerate(slices):
        core = cores[turn % len(cores)]
        label = f"{routine.title}: {core.label}"
        if passes > 1:
            label += f", pass {turn // len(cores) + 1} of {passes}"
        steps.append(
            RoutineStep(routine.key, label, routine.algorithms, slice_seconds, core.cpus[:1], core.index, fixed=turn_seconds is not None)
        )
    return steps


def describe_selection(test_key: str, selections: tuple[RoutineSelection, ...] | list[RoutineSelection]) -> str:
    """The selected routines and their times on one line, e.g. "SFTv4 5 min, Core cycling 12 min"."""
    parts = []
    for selection in selections:
        routine = find_routine(test_key, selection.key)
        part = f"{routine.title if routine else selection.key} {selection.minutes} min"
        details = []
        if selection.cores is not None:
            details.append(f"core{'s' if len(selection.cores) != 1 else ''} {format_core_list(selection.cores)}")
        if selection.turn_seconds:
            details.append(f"{selection.turn_seconds} s per core")
        if details:
            part += f" ({'; '.join(details)})"
        parts.append(part)
    return ", ".join(parts)


def rotation_timing(seconds: int, algorithm_count: int, longest_turn: int) -> tuple[int, int]:
    """(seconds per test, total seconds) for a y-cruncher run that rotates its tests within `seconds`.

    y-cruncher finishes the test it is in before it looks at the time limit, and takes whole
    seconds only, so a run ends on time only as a whole number of equal turns. The total is the
    nearest such time: a second or two off `seconds` at most.
    """
    count = max(1, algorithm_count)
    turns = count * max(1, math.ceil(seconds / (count * longest_turn)))
    per_test = max(1, int(seconds / turns + 0.5))
    return per_test, per_test * turns


def ycruncher_stress_config(cpus: tuple[int, ...], algorithms: tuple[str, ...], seconds_per_test: int, seconds_total: int, memory_bytes: int) -> str:
    """A y-cruncher configuration file for a stress run on the given logical CPUs.

    The `stress` command line always loads every core; which cores to load can only be said in a
    configuration file (run with `y-cruncher config <file>`). The format is the one y-cruncher's
    own stress tester saves.
    """
    cores = " ".join(str(cpu) for cpu in cpus)
    tests = " ".join(f'"{algorithm}"' for algorithm in algorithms)
    return (
        "{\n"
        '    Action : "StressTest"\n'
        "    StressTest : {\n"
        "        AllocateLocally : true\n"
        f"        LogicalCores : [{cores}]\n"
        f"        TotalMemory : {memory_bytes}\n"
        f"        SecondsPerTest : {seconds_per_test}\n"
        f"        SecondsTotal : {seconds_total}\n"
        "        StopOnError : true\n"
        f"        Tests : [{tests}]\n"
        "    }\n"
        "}\n"
    )
