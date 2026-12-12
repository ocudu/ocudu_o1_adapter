# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""This module provides a ConfigManager class to manage and update the configuration of a gNB / CU / DU.

The NETCONF-tree -> gNB YAML projection itself lives in netconf_to_yaml; this module owns the
side-effecting half: the notification loop, restart-vs-runtime classification, template
rendering and RU forwarding.
"""

import asyncio
import json
import logging
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List
from xml.sax.saxutils import escape

import ncclient
import xmltodict
import yaml
from deepdiff import DeepDiff
from jinja2 import Environment, exceptions as jinja2_exceptions, FileSystemLoader
from ncclient import NCClientError
from ncclient.xml_ import to_ele

import live_update
from alarm_defs import AlarmId
from netconf_to_yaml import (
    active_job_ids,
    all_cells_energy_saving,
    extract_cell_config,
    extract_cell_states,
    extract_cells_config,
    extract_cucp_config,
    extract_cuup_config,
    extract_energy_saving_cells,
    extract_ntn_satellites,
    extract_perf_metric_jobs,
    extract_rrm_policy_ratio_config,
    extract_ssb_runtime_config,
    extract_top_level_config,
    get_du_cell_config,
)
from remote_commands import WsRemoteCommands
from ru_forwarder import forward_nodes_filter
from ru_provisioner import PHASE_ACTIVE, PHASE_CARRIERS_NOT_READY, PHASE_ENERGY_SAVING
from state import AppState
from xml_utils import ensure_list, lock_contended

# take_notification() blocks off the event loop and returns the instant ncclient
# queues a server-pushed <notification>, so config changes are handled event-driven
# with ~0 latency. This timeout is only a wake-up tick that lets the worker re-check
# the stop event / connection state between notifications; it is not added latency.
NOTIFICATION_TICK = 1  # seconds

# The adapter fetches only the nodes it renders (ManagedElement) or forwards to the RU.
# The rest of the running datastore holds the netconf-server's keystore (cleartext
# private keys), its users and NACM, which the adapter must not hold or log.
MANAGED_ELEMENT_NODE = '<ManagedElement xmlns="urn:3gpp:sa5:_3gpp-common-managed-element"/>'
YANG_LIBRARY_NS = "urn:ietf:params:xml:ns:yang:ietf-yang-library"


# pylint: disable=too-many-instance-attributes,logging-fstring-interpolation,too-many-arguments,too-many-positional-arguments,too-many-lines


def build_template_context(raw_config, profile):
    """The template context of one profile's YAML config, from a NETCONF get-config dict.

    Everything write_full_config renders comes from here; the same context renders a config
    offline (render_yaml), which is what makes the datastore -> YAML direction testable without
    a server.
    """
    # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    top_level_config = extract_top_level_config(raw_config)
    ofh_cell_config, du_cell_config = extract_cells_config(raw_config)
    cell_config = extract_cell_config(raw_config, du_cell_config)
    cucp_config = extract_cucp_config(raw_config, du_cell_config)
    cuup_config = extract_cuup_config(raw_config)
    # NTNFunction is a ManagedElement-level IOC, so the satellites it defines are shared by every
    # cell and render as the top-level ntn block rather than per-cell.
    ntn_satellites = extract_ntn_satellites(raw_config)

    # DU F1 addresses (standalone 'du' app only; gnb/cu wire F1 in-process). The DU is the
    # F1-C client: EP_F1C remoteAddress -> f1ap.addrs, localAddress -> f1ap.bind_addrs. The DU's
    # own F1-U bind address comes from EP_F1U localAddress -> f1u.socket[].bind_addr.
    f1ap_config = {}
    f1u_config = {}
    if profile == "du":
        try:
            ep_f1c = raw_config["data"]["ManagedElement"]["GNBDUFunction"]["EP_F1C"]["attributes"]
            f1ap_config = {
                "addrs": ep_f1c["remoteAddress"],
                "bind_addrs": ep_f1c["localAddress"]["ipAddress"],
            }
        except KeyError as e:
            logging.warning(f"Couldn't extract DU F1-C config: {e}")
        try:
            ep_f1u = raw_config["data"]["ManagedElement"]["GNBDUFunction"]["EP_F1U"]["attributes"]
            f1u_config = {"socket": [{"bind_addr": ep_f1u["localAddress"]["ipAddress"]}]}
            # Optional GTP-U bind/peer UDP ports (OCUDU EP_F1U extension). When absent the
            # gNB applies its own default (2152), so only emit them when explicitly set.
            ports = ep_f1u.get("ocudu_ep_f1u_extensions") or {}
            if "bind_port" in ports:
                f1u_config["bind_port"] = ports["bind_port"]
            if "peer_port" in ports:
                f1u_config["peer_port"] = ports["peer_port"]
        except KeyError as e:
            logging.warning(f"Couldn't extract DU F1-U config: {e}")

    # Function extensions (DU/CU-CP/CU-UP). testmode/hal/remote_control live only on
    # the DU; log lives on any function (first-wins); buffer_pool sits on one function only
    # (YANG 'when'); pcap entries are merged across all functions; metrics_extensions is now
    # per-function and gets merged; trace takes its common leaves from one owner (YANG 'when': the
    # CU-CP, else the DU, else the CU-UP) and merges the layers and schedtrace each function declares
    testmode_config = {"enabled": False}
    log_config: Dict[str, Any] = {}
    trace_config: Dict[str, Any] = {}
    buffer_pool_config: Dict[str, Any] = {}
    hal_config = {}
    metrics_config: Dict[str, Any] = {}
    expert_phy_config = {}
    expert_execution_config: Dict[str, Any] = {}
    remote_control_config = {}
    pcap_config: Dict[str, Any] = {}
    ru_dummy_config = {}
    ru_sdr_config = {}
    e2_config: Dict[str, Any] = {}
    du_config: Dict[str, Any] = {}
    qos_by_5qi: Dict[str, Dict[str, Any]] = {}
    srbs_config: List[Any] = []

    managed_element = raw_config.get("data", {}).get("ManagedElement", {})
    trace_owner = next(
        (key for key in ("GNBCUCPFunction", "GNBDUFunction", "GNBCUUPFunction") if key in managed_element), None
    )
    for func_key, ext_key in (
        ("GNBDUFunction", "ocudu_gnbdufunction_extensions"),
        ("GNBCUCPFunction", "ocudu_gnbcucpfunction_extensions"),
        ("GNBCUUPFunction", "ocudu_gnbcuupfunction_extensions"),
    ):
        try:
            ext = managed_element[func_key][ext_key]
        except (KeyError, TypeError):
            continue

        testmode = ext.get("ocudu_gnbdufunction_testmode_extensions")
        if testmode is not None:
            testmode_config = testmode
        hal = ext.get("ocudu_hal_extensions")
        if hal is not None:
            hal_config = hal
        expert_phy = ext.get("ocudu_expert_phy_extensions")
        if expert_phy is not None:
            expert_phy_config = expert_phy
        # The shared options sit on one function only (YANG 'when'), the others carry their own
        # (DU threads and affinities, CU-UP queues), so merge them.
        expert_execution = ext.get("ocudu_expert_execution_extensions") or {}
        for key, value in expert_execution.items():
            if isinstance(value, dict) and key != "cell_affinities":
                expert_execution_config.setdefault(key, {}).update(value)
            else:
                expert_execution_config[key] = value
        remote = ext.get("ocudu_remote_control_extensions")
        if remote is not None:
            remote_control_config = remote
        ru_dummy = ext.get("ocudu_ru_dummy_extensions")
        if ru_dummy is not None:
            ru_dummy_config = ru_dummy
        ru_sdr = ext.get("ocudu_ru_sdr_extensions")
        if ru_sdr is not None:
            ru_sdr_config = ru_sdr
        buffer_pool = ext.get("ocudu_buffer_pool_extensions")
        if buffer_pool is not None:
            buffer_pool_config = buffer_pool
        # The gNB reads one qos list; each function models only its own subsections of it,
        # so merge the entries by five_qi. srbs exists on the DU only.
        for entry in ensure_list(ext.get("qos")):
            qos_by_5qi.setdefault(entry["five_qi"], {}).update(entry)
        if "srbs" in ext:
            srbs_config = ensure_list(ext["srbs"])
        # Each function brings its enable_*_e2 leaf; the shared RIC connection leaves sit on the
        # CU-CP when there is one (YANG 'when' removes them from DU/CU-UP), so a plain merge
        # yields the gNB 'e2' section.
        e2_config.update(ext.get("ocudu_e2_extensions") or {})
        # The CU-UP has its own warn_on_drop (cu_up.warn_on_drop), so only the DU's maps to du.*.
        if func_key == "GNBDUFunction" and "warn_on_drop" in ext:
            du_config["warn_on_drop"] = ext["warn_on_drop"]

        if not log_config:
            log = ext.get("ocudu_log_extensions")
            if log is not None:
                log_config = log

        metrics = ext.get("ocudu_metrics_extensions")
        if metrics is not None:
            for key, value in metrics.items():
                if key in ("periodicity", "layers") and isinstance(value, dict):
                    metrics_config.setdefault(key, {}).update(value)
                else:
                    metrics_config[key] = value

        pcap = ext.get("ocudu_pcap_extensions") or {}
        pcap_config.update(pcap)

        for key, value in (ext.get("ocudu_trace_extensions") or {}).items():
            if isinstance(value, dict):
                trace_config.setdefault(key, {}).update(value)
            elif func_key == trace_owner:
                trace_config[key] = value
    # The YANG keeps the thread containers flat; the gNB expects them under expert_execution.threads.
    threads = {
        key: expert_execution_config.pop(key)
        for key in ("main_pool", "upper_phy", "ofh", "lower_phy")
        if key in expert_execution_config
    }
    if threads:
        expert_execution_config["threads"] = threads
    ofh_affinities = expert_execution_config.get("affinities", {}).get("ofh") or {}
    if "txrx_cpus" in ofh_affinities:
        expert_execution_config["affinities"]["ofh"] = {
            **ofh_affinities,
            "txrx_cpus": ensure_list(ofh_affinities["txrx_cpus"]),
        }
    # cell_affinities is keyed by NRCellDU id; the gNB takes one entry per cell in cell order.
    affinities_by_cell = {
        entry["cell"]: entry for entry in ensure_list(expert_execution_config.pop("cell_affinities", None))
    }
    if affinities_by_cell:
        expert_execution_config["cell_affinities"] = [
            {
                key: value
                for key, value in affinities_by_cell.get(cell["id"], {"ru_pinning": "mask"}).items()
                if key != "cell"
            }
            for cell in get_du_cell_config(raw_config)
        ]

    for key in ("addrs", "bind_addrs"):
        if key in e2_config:
            # Quoted: PyYAML cannot parse a plain '::1' inside a flow sequence.
            e2_config[key] = json.dumps(ensure_list(e2_config[key]))

    return {
        "top_level_config": top_level_config,
        "ofh_cells": ofh_cell_config,
        "du_cells": du_cell_config,
        "cucp_config": cucp_config,
        "cuup_config": cuup_config,
        "testmode_config": testmode_config,
        "log_config": log_config,
        "trace_config": trace_config,
        "buffer_pool_config": buffer_pool_config,
        "hal_config": hal_config,
        "expert_phy_config": expert_phy_config,
        "expert_execution_config": expert_execution_config,
        "metrics_config": metrics_config,
        "remote_control_config": remote_control_config,
        "pcap_config": pcap_config,
        "cell_config": cell_config,
        "ntn_satellites": ntn_satellites,
        "ru_dummy_config": ru_dummy_config,
        "ru_sdr_config": ru_sdr_config,
        "e2_config": e2_config,
        "du_config": du_config,
        "qos_config": list(qos_by_5qi.values()),
        "srbs_config": srbs_config,
        "f1ap_config": f1ap_config,
        "f1u_config": f1u_config,
    }


def render_yaml(raw_config, profile, template_filename, template_dir="templates/"):
    """Render one profile's YAML config from a NETCONF get-config dict (no file is written)."""
    environment = Environment(loader=FileSystemLoader(template_dir))
    template = environment.get_template(template_filename)
    return template.render(**build_template_context(raw_config, profile))


class ConfigManager:
    """
    ConfigManager is responsible for managing and updating the configuration of a gNB / CU / DU.
    It retrieves the configuration, detects changes, and updates the runtime configuration
    or triggers a full restart if necessary. The updated configuration is written to a file.

    Attributes:
        netconf_manager (NetconfManager): The NETCONF manager instance for retrieving configurations.
        datastore (str): The datastore source for the NETCONF configuration.
        output_filename (str): The filename where the full configuration will be written.
        template_filename (str): The filename of the template used for rendering the configuration file.
    """

    _RUNTIME_UPDATABLE_PARAMS = [
        "ssb_block_power_dbm",
        "RRMPolicyRatio",
        "PerfMetricJob",
        "CESManagementFunction",
        "ocudu_nrcellcu_extensions",
    ]
    # Datastore nodes of the SIB2/3/4 and mobility config, which a running gNB takes over sib_update and the
    # mobility_* commands (live_update); the rendered config decides which commands, or a restart.
    _LIVE_MARKERS = [
        "['ocudu_nrcelldu_sib_extensions']['sib2']",
        "['ocudu_nrcelldu_sib_extensions']['sib3']",
        "['ocudu_nrcelldu_sib_extensions']['sib4']",
        "['ocudu_gnbcucpfunction_mobility_extensions']['report_configs']",
        "['ocudu_nrcellcu_mobility_extensions']",
        "['NRCellRelation']",
        "['NRNetwork']",
        "['NRCellCU']",
    ]
    _CELL_SWITCH_TIMEOUT = 30  # seconds for a cell switch-off/on to complete
    _RESTART_WAIT = 60  # seconds a change waits for the restart an earlier change asked for
    _CARRIER_SWITCH_TIMEOUT = 120  # seconds for the O-RU carriers to settle; the latency depends on the O-RU
    _ENERGY_SAVING_RETRY = 60  # seconds between retries of a failed energy-saving switch
    _CELL_STATE_RETRY = 30  # seconds between retries of a cell's admin_state or cell_barred

    def __init__(
        self,
        state: AppState,
        netconf_manager,
        datastore,
        output_filename,
        template_filename,
        ru_forward_enabled,
        profile="gnb",
        ves=None,
        mplane=None,
        alarm_mgr=None,
    ):
        # execute the base constructor
        self.netconf_manager = netconf_manager
        self.datastore = datastore
        self.output_filename = output_filename
        self.template_filename = template_filename
        self.last_config = None
        self.state = state
        self._ws = WsRemoteCommands(state.ws_send_queue, state.ws_replies)  # Inject shared WS queue/replies
        self._ru_forward_enabled = ru_forward_enabled
        self._render_enabled = profile != "ru"
        self._profile = profile
        self._filter_xml = None
        self._ves = ves
        self._mplane = mplane  # MplaneSession when this adapter manages the O-RU, else None
        self._alarm_mgr = alarm_mgr
        self._ws_connects_seen = 0
        self._cell_retry_at = 0.0  # when the cells that are not in their state yet are looked at again

    def _build_filter_xml(self):
        """Subtree filter over ManagedElement (rendering profiles) and, with --ru_forward,
        the forwarded nodes the server implements."""
        implemented = set()
        if self._ru_forward_enabled:
            library = self.netconf_manager.get(filter=("subtree", f'<yang-library xmlns="{YANG_LIBRARY_NS}"/>'))
            implemented = {
                module.findtext(f"{{{YANG_LIBRARY_NS}}}namespace")
                for module in ET.fromstring(library.data_xml).iter(f"{{{YANG_LIBRARY_NS}}}module")
            }
        return forward_nodes_filter(implemented, [MANAGED_ELEMENT_NODE] if self._render_enabled else [])

    def _get_config_xml(self):
        """Fetch the nodes the adapter renders or forwards."""
        if self._filter_xml is None:
            self._filter_xml = self._build_filter_xml()
        return self.netconf_manager.get_config(source=self.datastore, filter=to_ele(self._filter_xml)).data_xml

    async def process_config_update(self):
        """
        Retrieve the filtered config and apply changes
        """
        raw_xml = self._get_config_xml()
        raw_config = xmltodict.parse(raw_xml)

        # Create diff between old and new config. Always paired (cutoff_intersection_for_pairs): a change in
        # most entries of a list, a leaf in every NRCellCU say, is reported as those leaves and not as whole
        # entries, which the classification below cannot tell from a new cell.
        diff = DeepDiff(self.last_config, raw_config, ignore_order=True, cutoff_intersection_for_pairs=1)
        if not diff:
            logging.debug("No config change detected")
            return

        # RU profile: forward raw config only, skip gNB-shaped diff classification.
        if not self._render_enabled:
            self.write_full_config(raw_config, raw_xml)
            return

        logging.debug(f"Config change detected: {diff}")
        runtime_updatable, live = self._classify(diff)
        if (
            runtime_updatable
            and not self.state.session_state.get("ws_connected")
            and self._renders_differently(raw_config)
        ):
            # No session to send the runtime commands over (the gNB may be restarting and have read the file
            # already): a restart is what makes sure the gNB runs the new config. A change that leaves the config
            # file as it is (a PerfMetricJob) needs none: the next session subscribes to the metrics anyway.
            logging.info("Runtime change without a WebSocket session, restarting instead")
            runtime_updatable = False

        if runtime_updatable:
            logging.debug("Only runtime updatable parameters changed, no need to restart application")
            old_config = self.last_config
            await self.update_runtime_config(raw_config, diff)
            if not live or await self._apply_live(old_config, raw_config):
                self.write_full_config(raw_config, raw_xml)
                return
        if self.write_full_config(raw_config, raw_xml):
            # The file first: the restarted gNB reads it.
            self._request_restart()
            await self._wait_for_restart()

    async def _wait_for_restart(self):
        """Hold back the next change until the gNB has restarted (a new WS session), so a runtime change that
        follows reaches the restarted gNB over its remote control. Bounded: a gNB that does not come back stops
        holding up the changes after _RESTART_WAIT seconds."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._RESTART_WAIT
        while self.state.restart_req or not self.state.session_state.get("ws_connected"):
            if loop.time() > deadline:
                logging.warning("The gNB has not restarted yet, going on with the next change")
                return
            await asyncio.sleep(0.5)

    def _renders_differently(self, raw_config):
        """Whether the new config renders another gNB config file than the last one."""
        if self.last_config is None:
            return True
        try:
            old = render_yaml(self.last_config, self._profile, self.template_filename)
            return old != render_yaml(raw_config, self._profile, self.template_filename)
        except jinja2_exceptions.UndefinedError:
            return True

    def _classify(self, diff):
        """(runtime updatable, live): whether every changed key is one the running gNB takes without a restart,
        and whether any of them is a SIB2/3/4 or mobility key, which go over the live remote commands."""
        live = False
        try:
            for _, change in diff.items():
                # values_changed/type_changes map path -> change; *_item_added/removed are bare paths
                for key in change.keys() if isinstance(change, dict) else change:
                    if any(item in key for item in self._RUNTIME_UPDATABLE_PARAMS):
                        continue
                    if any(marker in key for marker in self._LIVE_MARKERS):
                        live = True
                        continue
                    return False, False
        except (AttributeError, TypeError) as e:
            logging.debug(f"Couldn't determine if parameters can be updated: {e}")
            return False, False
        return True, live

    async def _apply_live(self, old_config, raw_config):
        """Apply a SIB2/3/4 or mobility change with sib_update and mobility_* commands; False when it cannot be
        applied that way (no WebSocket session, a change the commands cannot make, a refused command)."""
        try:
            old = live_update.load_rendered(render_yaml(old_config, self._profile, self.template_filename))
            new = live_update.load_rendered(render_yaml(raw_config, self._profile, self.template_filename))
            paths = live_update.changed_paths(old, new)
            others = [path for path in paths if not live_update.is_live_path(path)]
            if others:
                raise live_update.LiveUpdateError(f"the change also renders {', '.join(map(str, others[:3]))}")
            commands = live_update.sib_update_commands(new, paths)
            if any(live_update.is_live_mobility_path(path) for path in paths):
                commands += live_update.mobility_commands(old, new)
        except (
            live_update.LiveUpdateError,
            jinja2_exceptions.UndefinedError,
            yaml.YAMLError,
            KeyError,
            ValueError,
        ) as e:
            logging.info(f"SIB/mobility change cannot be applied live, restarting: {e}")
            return False
        for command in commands:
            try:
                reply = await self._ws.request(command)
            except (asyncio.TimeoutError, ConnectionError) as e:
                logging.warning(f"{command['cmd']} got no reply, restarting: {e!r}")
                return False
            if "error" in reply:
                return False
            logging.info(f"Applied {command['cmd']} live")
        return True

    def _request_restart(self):
        """Have the gNB restart to load the new config file.

        The restart stays pending (restart_req, /config-healthy NOK) until the gNB closes the WS session after
        quit, which it does when it exits. Without a WS session the next session sends quit as its first command,
        because a gNB that is still starting may have read the file before it changed. A gNB that takes quit but
        hangs keeps the restart pending, so a liveness probe on /config-healthy restarts it."""
        self.state.request_restart()
        if self.state.session_state.get("ws_connected"):
            logging.info("Full restart needed, sending quit cmd")
            self._ws.send_quit_command()
        else:
            logging.info("Full restart needed, quit cmd pending until the WebSocket connects")

    async def update_runtime_config(self, raw_config, diff):
        """
        Updates the runtime configuration of the DU cell.

        Args:
            raw_config (dict): The raw configuration data.
            diff (DeepDiff): The differences between the old and new configuration.
        """
        if "ssb_block_power_dbm" in str(diff):
            logging.info("Updating SSB power")

            # Send SSB update command
            self._ws.send_ssb_command(extract_ssb_runtime_config(raw_config))

        if "RRMPolicyRatio" in str(diff):
            logging.info("Updating RRM policy")
            rrm_policy_config = extract_rrm_policy_ratio_config(raw_config)

            # Send update command
            self._ws.send_rrm_policy_ratio_command(rrm_policy_config)

        # The cell states first: a cell that is locked and switched off in one change is off already when
        # the energy-saving switch waits for it.
        if "ocudu_nrcellcu_extensions" in str(diff):
            await self._apply_cell_states(raw_config)

        if "CESManagementFunction" in str(diff):
            await self._switch_energy_saving_cells(
                extract_energy_saving_cells(self.last_config),
                extract_energy_saving_cells(raw_config),
                all_cells_energy_saving(raw_config),
                self._admin_locked(raw_config),
            )

    @staticmethod
    def _admin_locked(raw_config):
        """The (plmn, nci) of the cells whose admin_state is locked (ocudu_nrcellcu_extensions)."""
        return {key for key, state in extract_cell_states(raw_config).items() if state["locked"]}

    async def _apply_cell_states(self, raw_config):
        """Bring every cell that carries ocudu_nrcellcu_extensions to its admin_state and cell_barred.

        The cell's state is read from the CU-CP first and only what differs is sent, the bar before the
        lock: the CU-CP refuses a cell_lock for a cell that is locked already.

        A cell that carried the extension in the config before this one (last_config) and lost it goes
        back to OCUDU's defaults, unlocked and not barred, which is what the config file says of it from
        then on. It is remembered (cell_state_released) until it is there or carries the extension again.
        A cell that never carried the extension is not touched.

        A cell has one lock and two reasons for it, so a cell that energy saving has off is not unlocked
        here: one it is asked to switch off, one whose switch-on is still to come (asked for in the config
        before this one: the switch-on follows this and brings the O-RU carriers back first) and one
        whose switch is waiting for its retry. Its switch-on leaves an administratively locked cell
        locked (_switch_energy_saving_cells).

        A cell the CU-CP does not know yet (its DU has not connected), a refused command and a state that
        does not show in time are retried (run) until the cell holds its state or the request changes. So is
        a cell that was sent a command, whatever the reply: the CU-CP answers when the command is scheduled
        and has the new state at once, and puts the old one back when the DU fails the update. The next pass
        reads such a cell again.
        """
        wanted = extract_cell_states(raw_config)
        self.state.cell_state_released.update(extract_cell_states(self.last_config).keys() - wanted.keys())
        self.state.cell_state_released.difference_update(wanted)
        for key in self.state.cell_state_released:
            wanted[key] = {"locked": False, "barred": False}
        energy_saving = {
            key
            for config in (self.last_config, raw_config)
            for key, cell in extract_energy_saving_cells(config).items()
            if cell["control"] == "toBeEnergySaving"
        } | set(self.state.energy_saving_retry)
        pending = set()  # the cells that are not in their state yet
        for (plmn, nci), want in wanted.items():
            cgi = {"plmn": plmn, "nci": nci}
            try:
                status = (await self._ws.request({"cmd": "cell_status", "cgi": cgi})).get("result")
                if not status:
                    logging.info(f"Cell state: the CU-CP does not have cell {cgi} yet")
                    pending.add((plmn, nci))
                    continue
                if bool(status.get("cell_barred")) != want["barred"]:
                    cmd = "cell_bar" if want["barred"] else "cell_unbar"
                    logging.info(f"Cell state: {cmd} cell {cgi}")
                    pending.add((plmn, nci))
                    await self._ws.request({"cmd": cmd, "cgi": cgi})
                admin_state = status.get("admin_state")
                if want["locked"] and admin_state == "unlocked":
                    cmd, target = "cell_lock", "locked"
                elif not want["locked"] and admin_state == "locked" and (plmn, nci) not in energy_saving:
                    cmd, target = "cell_unlock", "unlocked"
                else:
                    # In its state, or locking (shutting_down) and looked at again by the retry.
                    if admin_state not in ("locked", "unlocked"):
                        pending.add((plmn, nci))
                    continue
                logging.info(f"Cell state: {cmd} cell {cgi}")
                pending.add((plmn, nci))
                if "error" not in await self._ws.request({"cmd": cmd, "cgi": cgi}):
                    await self._wait_cell_status(cgi, lambda r, t=target: r.get("admin_state") == t)
                    logging.info(f"Cell state: cell {cgi} is {target}")
            except (asyncio.TimeoutError, ConnectionError) as e:
                logging.warning(f"Cell state: cell {cgi} not in its state yet: {e!r}")
                pending.add((plmn, nci))
        self.state.cell_state_released.intersection_update(pending)
        self.state.cell_state_retry = bool(pending)
        self._cell_retry_at = asyncio.get_running_loop().time() + self._CELL_STATE_RETRY

    async def _switch_energy_saving_cells(self, old_cells, new_cells, carriers_off, admin_locked=frozenset()):
        """Switch off (toBeEnergySaving) or on every cell whose energySavingControl changed.

        A removed CESManagementFunction or energySavingControl counts as toBeNotEnergySaving.
        carriers_off: every cell is to be off, so the O-RU carriers go down too, once every
        switch-off here has succeeded. A failed switch is retried (run) until it succeeds or the
        request for the cell changes.

        admin_locked: the cells whose admin_state is locked. A switch-on leaves such a cell locked.
        A switch-off sends nothing to a cell that is locked already, by its admin_state or by anything
        else (the CU-CP refuses a cell_lock for a locked cell), and only waits for it to be off.
        """
        switched_off = []  # one result per switch-off attempted here
        for plmn, nci in old_cells.keys() | new_cells.keys():
            new_cell = new_cells.get((plmn, nci))
            to_energy_saving = (new_cell or {}).get("control") == "toBeEnergySaving"
            if to_energy_saving == (old_cells.get((plmn, nci), {}).get("control") == "toBeEnergySaving"):
                continue
            # TODO: cell_lock/cell_unlock stand in for a CU-CP energy-saving switch-off/on, so
            # the switch shows as an admin lock, and switch-on also unlocks a cell another remote-control
            # client locked; replace once the CU-CP has an energy-saving state (ocudu/ocudu#995, #996).
            cmd = "cell_lock" if to_energy_saving else "cell_unlock"
            cgi = {"plmn": plmn, "nci": nci}
            # Pending until it succeeds; replaces an earlier retry of the cell.
            self.state.energy_saving_retry[(plmn, nci)] = old_cells.get((plmn, nci), {})
            # Switch-on: the carriers first, so the cell never comes up without them.
            if not to_energy_saving and not await self._switch_ru_carriers(False):
                logging.warning(f"Energy saving: O-RU carriers not back, cell {cgi} stays off until the retry")
                continue
            # The cell's lock is not always this switch's to change: an administratively locked cell stays
            # locked whatever energy saving asks for, and a cell that is locked already, or locking, takes
            # no cell_lock. A switch-off still waits until the cell is off, for the carriers.
            held = (plmn, nci) in admin_locked
            if to_energy_saving:
                switched_off.append(False)
            target = ("locked", "disabled") if to_energy_saving or held else ("unlocked", "enabled")
            try:
                held = await self._cell_locked(cgi) if to_energy_saving else held
                if not held:
                    logging.info(f"Energy saving: {cmd} cell {cgi}")
                    if "error" in await self._ws.request({"cmd": cmd, "cgi": cgi}):
                        continue
                elif to_energy_saving:
                    logging.info(f"Energy saving: cell {cgi} is locked already, no {cmd}")
                else:
                    logging.info(f"Energy saving: cell {cgi} is administratively locked, no {cmd}")
                if to_energy_saving or not held:
                    await self._wait_cell_status(
                        cgi, lambda r, t=target: (r.get("admin_state"), r.get("operational_state")) == t
                    )
            except (asyncio.TimeoutError, ConnectionError) as e:
                logging.warning(f"Energy saving: {cmd} cell {cgi} failed: {e!r}")
                continue
            logging.info(f"Energy saving: cell {cgi} is {target[0]}/{target[1]}")
            del self.state.energy_saving_retry[(plmn, nci)]
            if to_energy_saving:
                switched_off[-1] = True
            # No NRCellDU to report on (None) for an administratively locked cell: it is off before the switch
            # and after it. A cell that took no cell_lock because it was locked already is reported: it may
            # be this switch's own lock that showed late (a retry), and its switch-on reports the way back.
            await self._report_energy_saving(
                new_cell,
                None if (plmn, nci) in admin_locked else (new_cell or old_cells[(plmn, nci)])["du_dn"],
                to_energy_saving,
            )
        # After the loop, so no cell is still up on sleeping carriers; the cells are off either
        # way, a carrier failure raises the alarm.
        if carriers_off and switched_off and all(switched_off):
            await self._switch_ru_carriers(True)

    async def _reapply_energy_saving(self):
        """Switch the energy-saving cells off again on a new WS session: a restarted gNB brings them back up."""
        cells = extract_energy_saving_cells(self.last_config)
        carriers_off = all_cells_energy_saving(self.last_config)
        relock = {}
        for (plmn, nci), cell in cells.items():
            if cell["control"] != "toBeEnergySaving":
                continue
            cgi = {"plmn": plmn, "nci": nci}
            try:
                # The gNB starts its remote server before F1 setup: wait until the CU-CP has the cell up.
                status = await self._wait_cell_status(
                    cgi, lambda r: r.get("admin_state") == "locked" or r.get("operational_state") == "enabled"
                )
            except (asyncio.TimeoutError, ConnectionError) as e:
                logging.warning(f"Energy saving: cell {cgi} not back after reconnect: {e!r}")
                # Its state is unknown, so the carriers stay as they are.
                carriers_off = False
                continue
            if status["admin_state"] != "locked":
                relock[(plmn, nci)] = cell
        if relock:
            await self._switch_energy_saving_cells({}, relock, carriers_off, self._admin_locked(self.last_config))
        elif carriers_off:
            # Only the adapter restarted: every cell is still off, keep the carriers down too.
            await self._switch_ru_carriers(True)

    async def _retry_energy_saving(self):
        """Retry the failed cell switches whose request still stands, else a failed carrier switch-off."""
        retry, self.state.energy_saving_retry = self.state.energy_saving_retry, {}
        cells = extract_energy_saving_cells(self.last_config)
        carriers_off = all_cells_energy_saving(self.last_config)
        if retry:
            logging.info(f"Energy saving: retrying the switch of cells {sorted(retry)}")
            # A cell whose request changed since compares equal to its retry entry and is dropped.
            await self._switch_energy_saving_cells(
                retry,
                {key: cell for key, cell in cells.items() if key in retry},
                carriers_off,
                self._admin_locked(self.last_config),
            )
        elif self.state.ru_carriers_off_retry and carriers_off:
            logging.info("Energy saving: retrying the O-RU carrier switch-off")
            await self._switch_ru_carriers(True)

    async def _switch_ru_carriers(self, to_energy_saving):
        """Put the O-RU carriers to sleep (or INACTIVE) or back to ACTIVE, and wait for their state.

        Returns True when done or when this adapter manages no O-RU; otherwise raises
        RU_CARRIER_SWITCH_FAILURE and returns False.
        """
        if self._mplane is None:
            return True
        # TODO: all carriers of the one O-RU go down only once every cell is off; per-cell carrier
        # mapping for multi-cell O-RUs.
        # Held before the edit, so a provisioning cycle on an M-plane reconnect does not wake them.
        self.state.ru_carriers_held = to_energy_saving
        deadline = asyncio.get_running_loop().time() + self._CARRIER_SWITCH_TIMEOUT
        while self._mplane.ru_config is None and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(1)
        states, target = {}, "READY"
        try:
            if self._mplane.ru_config is None:
                raise ConnectionError("no supervised M-plane session to the O-RU")
            states, target = await asyncio.to_thread(self._set_ru_carriers, self._mplane.ru_config, to_energy_saving)
        except (NCClientError, OSError) as e:
            logging.warning(f"Energy saving: O-RU carrier switch failed: {e!r}")
        done = bool(states) and all(state == target for state in states.values())
        # The O-RU readiness (/ru/ready) follows the switch, not only the last provisioning cycle.
        # A failed switch-off leaves the carriers in an unknown state, so the phase stays.
        if to_energy_saving:
            phase = PHASE_ENERGY_SAVING if done else None
        else:
            phase = PHASE_ACTIVE if done else PHASE_CARRIERS_NOT_READY
        if phase:
            self.state.ru_provision = {
                **self.state.ru_provision,
                "phase": phase,
                "carriers": dict(states),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        # A failed switch-on is retried with its cell; a failed switch-off on its own.
        self.state.ru_carriers_off_retry = to_energy_saving and not done
        if done:
            logging.info(f"Energy saving: O-RU carriers {states}")
            self._alarm_mgr.clear_alarm(AlarmId.RU_CARRIER_SWITCH_FAILURE, message="O-RU carriers switched")
            return True
        self._alarm_mgr.set_alarm(
            AlarmId.RU_CARRIER_SWITCH_FAILURE,
            message=f"O-RU carriers did not reach {target} for energy saving {'on' if to_energy_saving else 'off'}",
            details={name: str(state) for name, state in states.items()},
        )
        return False

    def _set_ru_carriers(self, ru_config, to_energy_saving):
        """Blocking half of _switch_ru_carriers: edit the carriers, then poll their state; returns (states, target)."""
        if not to_energy_saving:
            sent, target = ru_config.set_array_carriers_active("ACTIVE"), "READY"
        else:
            carriers = [carrier for _, carrier in ru_config.get_array_carriers(strict=True)]
            if carriers and all(carrier.get("active") == "INACTIVE" for carrier in carriers):
                # The O-RU rejects SLEEP for an INACTIVE carrier (one it deactivated on its own, or an
                # earlier fallback), so they stay INACTIVE.
                logging.info("Energy saving: O-RU carriers already INACTIVE, keeping them INACTIVE")
                sent, target = True, "DISABLED"
            else:
                try:
                    # a sleeping carrier keeps READY (o-ran-uplane-conf)
                    sent, target = ru_config.set_array_carriers_active("SLEEP"), "READY"
                except ncclient.operations.RPCError as err:
                    if lock_contended(err):
                        # SLEEP was never tried; failing the switch-off retries it
                        raise
                    logging.info("Energy saving: O-RU rejected SLEEP, deactivating the carriers instead")
                    sent, target = ru_config.set_array_carriers_active("INACTIVE"), "DISABLED"
        if not sent:
            # The role may not write o-ran-uplane-conf, so the carriers kept their state; an active
            # carrier also reads READY, which would pass for SLEEP.
            return {}, target
        states = ru_config.wait_for_carriers_ready(
            timeout_s=self._CARRIER_SWITCH_TIMEOUT, poll_interval_s=1, strict=True, target=target
        )
        return states, target

    async def _cell_locked(self, cgi):
        """Whether the CU-CP has the cell locked, or locking (shutting_down)."""
        result = (await self._ws.request({"cmd": "cell_status", "cgi": cgi})).get("result") or {}
        return result.get("admin_state") in ("locked", "shutting_down")

    async def _wait_cell_status(self, cgi, done):
        """Poll cell_status until done(result) holds and return that result, or time out."""
        deadline = asyncio.get_running_loop().time() + self._CELL_SWITCH_TIMEOUT
        while True:
            result = (await self._ws.request({"cmd": "cell_status", "cgi": cgi})).get("result") or {}
            if done(result):
                return result
            if asyncio.get_running_loop().time() > deadline:
                raise asyncio.TimeoutError(f"cell still {result}")
            await asyncio.sleep(1)

    async def _report_energy_saving(self, cell, du_dn, to_energy_saving):
        """Record energySavingState on the CES MOI and notify the SMO of it and of the NRCellDU cellState.

        cell is None when the SMO deleted the CESManagementFunction; du_dn is None without a local NRCellDU.
        """
        es_states = (
            ("isEnergySaving", "isNotEnergySaving") if to_energy_saving else ("isNotEnergySaving", "isEnergySaving")
        )
        cell_states = ("IDLE", "ACTIVE") if to_energy_saving else ("ACTIVE", "IDLE")
        if cell:
            me_id, cucp_id, cell_id, ces_id = [rdn.split("=", 1)[1] for rdn in cell["ces_dn"].split(",")]
            # TODO: energySavingState is config true in 3GPP, so it lives in the datastore the SMO
            # also writes; a replace of the MOI drops it until the next switch. Serve it as state if that bites.
            xml = f"""<config xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
  <ManagedElement xmlns="urn:3gpp:sa5:_3gpp-common-managed-element"><id>{escape(me_id)}</id>
    <GNBCUCPFunction xmlns="urn:3gpp:sa5:_3gpp-nr-nrm-gnbcucpfunction"><id>{escape(cucp_id)}</id>
      <NRCellCU xmlns="urn:3gpp:sa5:_3gpp-nr-nrm-nrcellcu"><id>{escape(cell_id)}</id>
        <CESManagementFunction xmlns="urn:3gpp:sa5:_3gpp-nr-nrm-cesmanagementfunction"><id>{escape(ces_id)}</id>
          <attributes><energySavingState>{es_states[0]}</energySavingState></attributes>
        </CESManagementFunction>
      </NRCellCU>
    </GNBCUCPFunction>
  </ManagedElement>
</config>"""
            try:
                self.netconf_manager.edit_config(target=self.datastore, config=xml)
            except (
                ncclient.operations.RPCError,
                ncclient.operations.OperationError,
                ncclient.operations.TimeoutExpiredError,
            ) as e:
                logging.warning(f"Energy saving: failed to set energySavingState on {cell['ces_dn']}: {e}")
            if self._ves:
                await asyncio.to_thread(
                    self._ves.send_moi_attribute_value_changes,
                    cell["ces_dn"],
                    {"energySavingState": es_states[0]},
                    {"energySavingState": es_states[1]},
                )
        # TODO: in a CU-DU split the NRCellDU belongs to the DU's adapter, so no cellState goes out;
        # report it from the DU's adapter once the DU metrics carry the cell state (ocudu/ocudu#998).
        if du_dn and self._ves:
            await asyncio.to_thread(
                self._ves.send_moi_attribute_value_changes,
                du_dn,
                {"cellState": cell_states[0]},
                {"cellState": cell_states[1]},
            )

    # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    def write_full_config(self, raw_config, raw_xml=None):
        """
        Writes the full configuration to a file based on the provided raw configuration.

        Args:
            raw_config (dict): The raw configuration data.
            raw_xml (str, optional): The raw NETCONF XML payload.
        """
        if raw_config is None:
            if raw_xml is None:
                raw_xml = self._get_config_xml()
            raw_config = xmltodict.parse(raw_xml)

        logging.debug(f"RAW xml:\n{raw_config}")

        # Store config
        self.last_config = raw_config
        if self.state.ru_carriers_held is None:
            # First config since start: tell the waiting O-RU provisioner whether to hold the carriers.
            self.state.ru_carriers_held = all_cells_energy_saving(raw_config)

        prev_active = active_job_ids(self.state.pm_jobs)
        self.state.pm_jobs = extract_perf_metric_jobs(raw_config)
        # Newly-active jobs need a fresh snapshot from the gNB (one-shot on subscribe).
        if active_job_ids(self.state.pm_jobs) - prev_active:
            self._ws.send_metrics_subscribe()

        if not self._render_enabled:
            self._enqueue_ru_forward_update(raw_xml)
            return True

        me_id = ((raw_config.get("data") or {}).get("ManagedElement") or {}).get("id")
        if self._ves and me_id and me_id != self._ves.managed_element_id:
            # off the event loop: the PNF registration it may send waits up to the VES POST timeout
            asyncio.get_running_loop().run_in_executor(None, self._ves.set_managed_element_id, me_id)

        # Render config file
        try:
            content = render_yaml(raw_config, self._profile, self.template_filename)
        except jinja2_exceptions.UndefinedError as e:
            logging.error(f"Template rendering error: {e}")
            return False

        with open(self.output_filename, mode="w", encoding="utf-8") as message:
            message.write(content)
            logging.info(f"Generating {self.output_filename}")
            logging.debug(f"Generated config:\n{content}")
        self.state.config_written_at = time.time()

        self._enqueue_ru_forward_update(raw_xml)

        return True

    def _enqueue_ru_forward_update(self, raw_xml):
        """Queue latest NETCONF config for RU forwarding."""
        if not self._ru_forward_enabled or raw_xml is None:
            return

        dropped = 0
        while not self.state.ru_update_queue.empty():
            try:
                self.state.ru_update_queue.get_nowait()
                self.state.ru_update_queue.task_done()
                dropped += 1
            except asyncio.QueueEmpty:
                break

        self.state.ru_update_queue.put_nowait(raw_xml)
        if dropped:
            logging.debug(f"Dropped {dropped} stale RU forwarding update(s)")
        logging.debug("Queued RU forwarding update")

    async def run(self, stop_event: asyncio.Event):
        """Main run loop of the config manager worker.

        Config changes are consumed event-driven: take_notification() waits on a
        worker thread (so the event loop isn't blocked) and returns the instant
        ncclient queues a server-pushed <notification>, so the change is processed
        with essentially no latency and without polling the running config.
        """
        logging.debug("Worker started")
        try:
            # Subscribe to notifications (default NETCONF stream)
            try:
                self.netconf_manager.create_subscription(stream_name="NETCONF", filter=None)
                logging.info("Subscribed to NETCONF notifications")
            except (ncclient.operations.OperationError, ncclient.operations.TimeoutExpiredError) as e:
                logging.warning(f"Failed to subscribe: {e}")

            retry_at = 0.0  # a retry left from before a NETCONF reconnect runs at once
            while not stop_event.is_set():
                if not self.netconf_manager.connected:
                    logging.info("NETCONF session no longer connected (worker)")
                    break

                if self.state.ws_connects != self._ws_connects_seen:
                    self._ws_connects_seen = self.state.ws_connects
                    # The gNB reads admin_state and cell_barred from its config file at start; this
                    # covers a gNB that started from an older file and an adapter that restarted.
                    # Before energy saving, as in update_runtime_config.
                    await self._apply_cell_states(self.last_config)
                    await self._reapply_energy_saving()

                # A cell that is not in its admin_state or cell_barred yet, or was sent a command, is looked
                # at again _CELL_STATE_RETRY seconds after the last pass, whatever started that pass: its DU
                # may connect at any time, and has answered a command by then.
                if self.state.cell_state_retry and asyncio.get_running_loop().time() >= self._cell_retry_at:
                    await self._apply_cell_states(self.last_config)

                # A failed energy-saving switch is retried every _ENERGY_SAVING_RETRY seconds, counted
                # from when it first shows up here.
                if not (self.state.energy_saving_retry or self.state.ru_carriers_off_retry):
                    retry_at = asyncio.get_running_loop().time() + self._ENERGY_SAVING_RETRY
                elif asyncio.get_running_loop().time() >= retry_at:
                    await self._retry_energy_saving()
                    retry_at = asyncio.get_running_loop().time() + self._ENERGY_SAVING_RETRY

                # Wait for a notification on a worker thread so the event loop isn't
                # blocked. A queued notification returns immediately; the tick timeout
                # only bounds how fast we notice stop_event / a dropped connection
                # between changes.
                notif = await asyncio.to_thread(self.netconf_manager.take_notification, True, NOTIFICATION_TICK)
                if notif is None:
                    continue

                logging.info(f"NETCONF notification received:\n{notif.notification_xml}")
                if "netconf-config-change" not in notif.notification_xml:
                    continue

                await self.process_config_update()

        finally:
            logging.debug("Worker stopped")
