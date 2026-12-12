# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Application state shared across tasks."""

import asyncio
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Optional, Set, Tuple


@dataclass()
class AppState:  # pylint: disable=too-many-instance-attributes
    """Simple class to state shared across tasks."""

    profile: str = ""  # --profile: gnb, du, cu, cucp, cuup or ru
    session_state = {
        "nc_connected": False,
        "ru_nc_connected": False,
        "ws_connected": False,
        "ru_supervised": False,  # persistent M-plane session holds a supervised RU
        "ru_mplane_state": "DISCONNECTED",  # mplane_session.RuSessionState surface
    }  # NETCONF and Websocket status
    ru_update_queue: asyncio.Queue[str] = asyncio.Queue()  # outgoing RU NETCONF updates as XML payloads

    ws_send_queue: asyncio.Queue[str] = asyncio.Queue()  # outgoing WS messages
    ws_received_queue: asyncio.Queue[dict] = asyncio.Queue()  # incoming WS messages
    # cmd -> futures awaiting its reply, oldest first (the gNB answers each command in order)
    ws_replies: Dict[str, Deque[asyncio.Future]] = field(default_factory=dict)

    ptp_stats_queue: asyncio.Queue[dict] = asyncio.Queue()  # PTP stats updates

    pm_metrics_queue: asyncio.Queue = asyncio.Queue()  # (target, envelope) tuples awaiting HTTP push
    pm_jobs: Dict[str, dict] = field(default_factory=dict)  # PerfMetricJob id -> attrs

    # the O-RU provisioner's outcome for the current connect cycle (ru_provisioner.ru_status reads it)
    ru_provision: Dict[str, Any] = field(
        default_factory=lambda: {"phase": "NOT_PROVISIONED", "sync_state": None, "carriers": {}, "updated_at": None}
    )

    # the O-RU information read on the current connect cycle (ru_config.parse_ru_info); empty before the first
    ru_info: Dict[str, Any] = field(default_factory=dict)

    restart_req = False  # a config change the gNB has not restarted for yet (/config-healthy NOK)
    config_written_at: Optional[float] = None  # when the gNB config file was last written (time.time())
    ws_connects = 0  # WS sessions opened so far; a new one may face a restarted gNB
    # O-RU carriers are down for energy saving: provisioning must not wake them. None until
    # the first NETCONF config says, when that config decides it (see o1_adapter.orchestrator).
    ru_carriers_held: Optional[bool] = False
    # Energy-saving switches to retry (ConfigManager.run): (plmn, nci) -> the cell's entry before the failed
    # switch, kept across NETCONF reconnects; and a carrier switch-off that failed while every cell is off.
    energy_saving_retry: Dict[Tuple[str, int], Dict[str, Any]] = field(default_factory=dict)
    ru_carriers_off_retry = False
    # A cell is not in the admin_state or cell_barred its NRCellCU asks for yet (ConfigManager.run retries).
    cell_state_retry = False
    # The (plmn, nci) of the cells that lost ocudu_nrcellcu_extensions and are not unlocked and unbarred yet.
    cell_state_released: Set[Tuple[str, int]] = field(default_factory=set)
    restart_requests = 0  # restarts asked for so far
    quit_for = None  # restart_requests when quit last went out, until the next WS session starts

    def request_restart(self):
        """A config change needs a gNB restart."""
        self.restart_req = True
        self.restart_requests += 1

    def quit_sent(self):
        """quit went out; the restart has happened once the gNB opens a new WS session."""
        self.quit_for = self.restart_requests

    def ws_session_started(self):
        """A new WS session: after a quit only a restarted gNB, which has read the config file, accepts one (a gNB
        whose remote control hangs fails the handshake), so the restart is done unless another change came after
        the quit went out."""
        if self.quit_for is not None and self.quit_for == self.restart_requests:
            self.restart_req = False
        self.quit_for = None

    def clear_restart(self):
        """The restart is known to be done (POST /restarted, --autoheal)."""
        self.restart_req = False
        self.quit_for = None
