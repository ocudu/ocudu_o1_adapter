# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Checks the interface versions the gNB reports against the ones this adapter is written for."""

import logging
from typing import Any, Dict, Optional, Tuple

from alarm_defs import AlarmId
from alarm_manager import AlarmManager

# Versions (major, minor) of the gNB interfaces this adapter is written for, as in OCUDU's interface_versions.h.
# The major version must match (a different one renamed or removed something the adapter uses), the minor one is
# the oldest supported (a later one only added something).
SUPPORTED_VERSIONS: Dict[str, Tuple[int, int]] = {
    "remote_control": (1, 0),
    "metrics": (1, 0),
}

# The "version" field of the remote control requests: the gNB rejects a request of a version it does not implement,
# instead of misreading it.
REMOTE_CONTROL_REQUEST_VERSION = ".".join(str(v) for v in SUPPORTED_VERSIONS["remote_control"])


def version_problem(interface: str, version: Any) -> Optional[str]:
    """Why the gNB's version of an interface is not supported, None if it is or the gNB reports none."""
    if version is None:
        return None
    expected_major, min_minor = SUPPORTED_VERSIONS[interface]
    try:
        major, minor = (int(v) for v in str(version).split("."))
    except ValueError:
        return f"gNB {interface} version {version} is not of the form major.minor"
    if major != expected_major or minor < min_minor:
        return (
            f"gNB {interface} version {version} is not supported "
            f"({expected_major}.{min_minor} or a later {expected_major}.x expected)"
        )
    return None


class InterfaceVersions:  # pylint: disable=too-few-public-methods
    """Raises INTERFACE_VERSION_MISMATCH while the gNB reports an unsupported version of any interface."""

    def __init__(self, alarm_mgr: Optional[AlarmManager] = None):
        self._alarm_mgr = alarm_mgr
        self._problems: Dict[str, str] = {}

    def check(self, interface: str, version: Any) -> None:
        """Check the gNB's version of an interface; None means a gNB older than the versioning of that interface."""
        problem = version_problem(interface, version)
        if version is None:
            logging.warning("gNB reports no %s version, assuming a gNB older than its versioning", interface)
        elif problem:
            logging.error("%s: the adapter may misread or misconfigure the gNB", problem)
        else:
            logging.info("gNB %s version %s", interface, version)

        if problem:
            self._problems[interface] = problem
        else:
            self._problems.pop(interface, None)
        if not self._alarm_mgr:
            return
        if self._problems:
            self._alarm_mgr.set_alarm(AlarmId.INTERFACE_VERSION_MISMATCH, message="; ".join(self._problems.values()))
        else:
            self._alarm_mgr.clear_alarm(AlarmId.INTERFACE_VERSION_MISMATCH, message="gNB interface versions supported")


if __name__ == "__main__":
    assert version_problem("metrics", "1.0") is None
    assert version_problem("metrics", "1.5") is None
    assert version_problem("metrics", None) is None
    assert "not supported" in str(version_problem("metrics", "2.0"))
    assert "not supported" in str(version_problem("metrics", "0.9"))
    assert "major.minor" in str(version_problem("remote_control", "1"))
    assert "major.minor" in str(version_problem("remote_control", "x.y"))
    assert REMOTE_CONTROL_REQUEST_VERSION == "1.0"
    print("ok")
