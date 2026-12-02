"""What the Windows system has: processor name and cores, video memory, drives to test, and when
it booted.

Everything here reads the registry or asks Windows directly, without administrator rights.
"""

from __future__ import annotations

import ctypes
import os
import struct
from dataclasses import dataclass
from typing import Iterable

import psutil

# GetSystemCpuSetInformation: SYSTEM_CPU_SET_INFORMATION entries of this type describe one logical
# processor each.
CPU_SET_INFORMATION_TYPE = 0
# Id, Group, LogicalProcessorIndex, CoreIndex, LastLevelCacheIndex, NumaNodeIndex, EfficiencyClass,
# AllFlags, SchedulingClass: the start of the CpuSet member, which follows Size and Type.
CPU_SET_FIELDS = struct.Struct("<IHBBBBBBB")
CPU_SET_HEADER = struct.Struct("<II")  # Size, Type
ERROR_INSUFFICIENT_BUFFER = 122


@dataclass(frozen=True)
class CpuCore:
    index: int  # position among the cores, counted from 0 in logical CPU order
    cpus: tuple[int, ...]  # its hardware threads as logical CPU numbers, lowest first
    performance: int = 0  # how fast Windows ranks it next to the other cores; 0 when it does not say

    @property
    def label(self) -> str:
        return f"core {self.index} (CPU {self.cpus[0]})"


@dataclass(frozen=True)
class CpuSet:
    """One logical processor as GetSystemCpuSetInformation describes it."""

    group: int  # processor group (machines with more than 64 logical processors have several)
    number: int  # LogicalProcessorIndex, within its group
    core: int  # CoreIndex: the LogicalProcessorIndex of the core's first thread, within the group
    efficiency_class: int  # higher on the performance cores of a hybrid processor
    scheduling_class: int  # higher on the cores Windows prefers for one busy thread (favoured cores)


@dataclass(frozen=True)
class StorageLocation:
    mountpoint: str  # the drive's root, "C:\\"
    device: str
    fstype: str


def parse_cpu_set_information(raw: bytes) -> list[CpuSet]:
    """The logical processors in a buffer GetSystemCpuSetInformation filled."""
    sets: list[CpuSet] = []
    offset = 0
    while offset + CPU_SET_HEADER.size <= len(raw):
        size, kind = CPU_SET_HEADER.unpack_from(raw, offset)
        if size < CPU_SET_HEADER.size:
            break
        start = offset + CPU_SET_HEADER.size
        if kind == CPU_SET_INFORMATION_TYPE and start + CPU_SET_FIELDS.size <= len(raw):
            _id, group, number, core, _cache, _node, efficiency, _flags, scheduling = CPU_SET_FIELDS.unpack_from(raw, start)
            sets.append(CpuSet(group, number, core, efficiency, scheduling))
        offset += size
    return sets


def _system_cpu_sets() -> list[CpuSet]:
    """Every logical processor of the machine (Windows 10 and later); empty when Windows cannot say."""
    if os.name != "nt":
        return []
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        query = kernel32.GetSystemCpuSetInformation
    except (AttributeError, OSError):
        return []
    query.argtypes = (ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p, ctypes.c_ulong)
    query.restype = ctypes.c_int
    length = ctypes.c_ulong(0)
    query(None, 0, ctypes.byref(length), None, 0)
    if not length.value:
        return []
    buffer = ctypes.create_string_buffer(length.value)
    if not query(buffer, length, ctypes.byref(length), None, 0):
        return []
    return parse_cpu_set_information(buffer.raw[: length.value])


def _group_offsets(groups: Iterable[int]) -> dict[int, int]:
    """The number of the first logical CPU of each processor group: the groups before it added up.

    Logical CPUs are numbered across the groups the way Task Manager and y-cruncher number them."""
    offsets: dict[int, int] = {}
    total = 0
    try:
        count = ctypes.WinDLL("kernel32").GetActiveProcessorCount
        count.argtypes = (ctypes.c_ushort,)
        count.restype = ctypes.c_ulong
    except (AttributeError, OSError):
        count = None
    for group in range(max(groups, default=0) + 1):
        offsets[group] = total
        total += int(count(group)) if count is not None else 64
    return offsets


def _allowed_cpus() -> set[int] | None:
    """The logical CPUs this process may run on; None when that cannot be read."""
    try:
        return set(psutil.Process().cpu_affinity())
    except (AttributeError, psutil.Error, OSError):
        return None


def cpu_cores(cpu_sets: list[CpuSet] | None = None, allowed: Iterable[int] | None = None) -> list[CpuCore]:
    """Physical cores this process may run on, each with its hardware threads.

    Windows ranks the cores of hybrid processors (efficiency class) and the favoured cores that
    boost the highest (scheduling class); `performance` carries that ranking when it tells the cores
    apart. Without Windows' processor information every logical CPU counts as a core of its own.
    """
    if cpu_sets is None:
        cpu_sets = _system_cpu_sets()
    if not cpu_sets:
        usable = sorted(set(allowed) if allowed is not None else (_allowed_cpus() or range(psutil.cpu_count() or 1)))
        return [CpuCore(index, (cpu,)) for index, cpu in enumerate(usable)]

    groups = {cpu_set.group for cpu_set in cpu_sets}
    offsets = _group_offsets(groups) if len(groups) > 1 else {next(iter(groups)): 0}
    if allowed is None and len(groups) == 1:
        allowed = _allowed_cpus()  # the affinity of a process covers one group only
    usable = set(allowed) if allowed is not None else None

    members: dict[tuple[int, int], list[int]] = {}
    ranking: dict[tuple[int, int], int] = {}
    for cpu_set in cpu_sets:
        cpu = offsets[cpu_set.group] + cpu_set.number
        if usable is not None and cpu not in usable:
            continue
        key = (cpu_set.group, cpu_set.core)
        members.setdefault(key, []).append(cpu)
        # One more than the classes, so that a ranking Windows gives is never 0.
        ranking.setdefault(key, (cpu_set.efficiency_class << 8 | cpu_set.scheduling_class) + 1)

    ordered = sorted((tuple(sorted(cpus)), key) for key, cpus in members.items())
    values = [ranking[key] for _cpus, key in ordered]
    tells_apart = len(set(values)) > 1
    return [
        CpuCore(index, cpus, values[index] if tells_apart else 0)
        for index, (cpus, _key) in enumerate(ordered)
    ]


def fastest_core(cores: list[CpuCore]) -> CpuCore | None:
    """The core Windows ranks highest (the lowest-numbered one when it ranks none): where the
    scheduler puts a single busy thread, and the core that boosts the furthest."""
    if not cores:
        return None
    return max(cores, key=lambda core: (core.performance, -core.index))


def detect_cpu_name() -> str:
    """Processor brand string, e.g. "AMD Ryzen 7 5800X 8-Core Processor" ("" if unavailable)."""
    if os.name != "nt":
        return ""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
    except OSError:
        return ""
    return " ".join(str(value).split())


def detect_vram_gb() -> float | None:
    """Dedicated video memory of the largest display adapter, from the driver's registry entries."""
    if os.name != "nt":
        return None
    import winreg

    class_key = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    largest = 0
    try:
        adapters = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, class_key)
    except OSError:
        return None
    with adapters:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(adapters, index)
            except OSError:
                break
            index += 1
            try:
                with winreg.OpenKey(adapters, name) as adapter:
                    # qwMemorySize is exact; the older MemorySize value tops out at 4 GB.
                    for value_name in ("HardwareInformation.qwMemorySize", "HardwareInformation.MemorySize"):
                        try:
                            value, _ = winreg.QueryValueEx(adapter, value_name)
                        except OSError:
                            continue
                        if isinstance(value, bytes):
                            value = int.from_bytes(value[:8], "little")
                        if isinstance(value, int) and value > 0:
                            largest = max(largest, value)
                            break
            except OSError:
                continue
    return largest / (1024 ** 3) if largest else None


def storage_locations() -> list[StorageLocation]:
    """Drives with a file system the storage phases can test, by their root ("C:\\")."""
    locations: list[StorageLocation] = []
    for partition in psutil.disk_partitions(all=False):
        if partition.fstype:
            locations.append(StorageLocation(partition.device, partition.device, partition.fstype))
    return locations


def read_boot_time() -> float:
    """When Windows started, in seconds since the epoch (0.0 when unknown)."""
    try:
        return float(psutil.boot_time())
    except (psutil.Error, OSError):
        return 0.0
