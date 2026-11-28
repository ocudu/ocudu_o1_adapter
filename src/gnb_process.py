# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""When the gNB process started, read from /proc.

The adapter sees the gNB's processes only where both share one process namespace, as the containers of a
Kubernetes pod with shareProcessNamespace do. /proc/<pid>/comm and /proc/<pid>/stat are readable by every user, also
for a gNB that runs as another user and with file capabilities.
"""

import os
from typing import Optional

# The OCUDU program each profile configures.
_PROGRAMS = {"gnb": "gnb", "du": "odu", "cu": "ocu", "cucp": "ocucp", "cuup": "ocuup"}

# /proc/stat btime has whole seconds, so a start time can be up to this much too early.
_BOOT_TIME_RESOLUTION = 1.0


def _boot_time(proc: str) -> float:
    with open(f"{proc}/stat", encoding="ascii") as stat:
        for line in stat:
            if line.startswith("btime "):
                return float(line.split()[1])
    raise ValueError("no btime in /proc/stat")


def start_time(profile: str, proc: str = "/proc") -> Optional[float]:
    """The start time (seconds since the epoch) of the newest process running the profile's OCUDU program, or None
    when there is none to see."""
    program = _PROGRAMS.get(profile)
    if program is None:
        return None
    try:
        boot = _boot_time(proc)
        ticks = os.sysconf("SC_CLK_TCK")
        entries = os.listdir(proc)
    except (OSError, ValueError):
        return None
    newest = None
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"{proc}/{entry}/comm", encoding="utf-8") as comm:
                if comm.read().strip() != program:
                    continue
            with open(f"{proc}/{entry}/stat", encoding="utf-8") as stat:
                # starttime is field 22; the command name in field 2 may hold spaces and parentheses
                started = boot + int(stat.read().rsplit(")", 1)[1].split()[19]) / ticks
        except (OSError, ValueError, IndexError):
            continue
        newest = started if newest is None else max(newest, started)
    return newest


def started_after(profile: str, when: float, proc: str = "/proc") -> bool:
    """Whether the gNB process started after `when` (seconds since the epoch); False when it cannot be told."""
    started = start_time(profile, proc)
    return started is not None and started > when + _BOOT_TIME_RESOLUTION
