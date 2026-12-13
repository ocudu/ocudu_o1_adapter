# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""
This module provides the RuConfig class that configures an O-RU over NETCONF/Mplane.

It is a library module shared by the stand-alone RU controller CLI and by the O1 adapter's
--ru_forward path.
"""

# pylint: disable=too-many-lines

import logging
import re
import time
import xml.dom.minidom
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.parsers.expat import ExpatError

import xmltodict
from jinja2 import Environment, FileSystemLoader
from ncclient.operations import rpc as rpc_ops
from ncclient.operations.errors import OperationError, TimeoutExpiredError
from ncclient.transport import errors as transport_errors
from ncclient.xml_ import to_ele

from fm_parsers import parse_active_alarms
from ofh_config_builder import (
    active_carrier_numerology,
    build_ofh_config,
    build_ofh_timing,
    compute_endpoint_numerology,
    compute_tdd_switching_points,
    endpoint_naming,
    frame_structure_scs,
    normalize_endpoint_entries,
    parse_module_capabilities,
    print_ofh_config,
    validate_switching_points,
)
from xml_utils import describe_rpc_errors, ensure_list, lock_contended, with_defaults_mode

# NACM account groups this client can act as — O-RAN WG4 M-plane specification,
# Table 6.5-1 "Mapping of account groupings to O-RU module privileges".
ROLE_SUDO = "sudo"
ROLE_HYBRID_ODU = "hybrid-odu"
ROLES = (ROLE_SUDO, ROLE_HYBRID_ODU)

# The YANG modules RuConfig writes or resets, per role (Table 6.5-1). hybrid-odu
# is the O-DU acting as the Mplane client in the hybrid architecture: it also
# holds write access to o-ran-delay-management and o-ran-module-cap per the
# table, but this class only reads those, so they are not listed. The
# ietf-interfaces template carries o-ran-interfaces augments (l2-mtu,
# vlan-tagging, class-of-service, mac-address, base-interface, vlan-id), which
# share the read-only standing of ietf-interfaces for hybrid-odu.
WRITABLE_MODULES = {
    ROLE_SUDO: frozenset(
        {
            "ietf-interfaces",  # set_ietf_interfaces (with the o-ran-interfaces augments)
            "o-ran-processing-element",  # set_oran_processing_elements
            "o-ran-uplane-conf",  # endpoints, array carriers, low-level links, TDD pattern + binding, activation
            "o-ran-performance-management",  # configure_perf_measurement
            "o-ran-sync",  # set_oran_sync_config
            "o-ran-supervision",  # supervision-watchdog-reset RPC
        }
    ),
    ROLE_HYBRID_ODU: frozenset({"o-ran-supervision", "o-ran-uplane-conf", "o-ran-processing-element"}),
}

# A datastore another client holds locked (the SMO, in a hybrid deployment) is
# retried after a wait (O-RAN WG4 M-plane specification, clause 9.1.5).
LOCK_ATTEMPTS = 5
LOCK_RETRY_INTERVAL_S = 2.0
_CAPABILITY_PREFIX = "urn:ietf:params:netconf:capability:"
# connection, reply-timeout and transport failures of an RPC
_FAILURES = (ConnectionError, TimeoutError, TimeoutExpiredError, transport_errors.TransportError)

# The measurement groups, each configured with its own two-phase edit: pm_config
# key prefix -> (YANG name prefix, object-units by preference, report-info).
_STATISTICS = ("MINIMUM", "MAXIMUM", "AVERAGE")
PM_MEASUREMENT_GROUPS = {
    "rx_window": ("rx-window", ("RU",), ("COUNT",)),
    "transceiver": ("transceiver", ("PORT_NUMBER",), ("MINIMUM", "MAXIMUM", "LATEST")),
    "tx": ("tx", ("RU",), ("COUNT",)),
    # the epe object-unit (a hardware class) is left to the O-RU
    "epe": ("epe", (), _STATISTICS),
    "symbol_rssi": ("symbol-rssi", ("RX-ARRAY-CARRIER",), _STATISTICS),
    "tssi": ("tssi", ("CARRIER_ARRAY_ELEMENT",), _STATISTICS),
    "rssi": ("rssi", ("CARRIER_ARRAY_ELEMENT",), _STATISTICS),
    "tx_antenna": ("tx-antenna", ("ARRAY_ELEMENT", "CONNECTOR_BAND"), _STATISTICS),
    "tx_output_power": (
        "tx-output-power",
        ("TX-ARRAY-CARRIER", "CONNECTOR", "ARRAY-CARRIER-CONNECTOR", "TX-ARRAY-ELEMENT", "ARRAY-CARRIER-ELEMENT"),
        _STATISTICS,
    ),
    "ethernet": ("ethernet", ("ETH_INTERFACE",), ("COUNT",)),
    "pim": ("pim", ("CARRIER_ARRAY_ELEMENT", "ARRAY_ELEMENT"), _STATISTICS),
}
# the groups whose report-info pm_config may set (<prefix>_report_info)
PM_REPORT_INFO_GROUPS = ("symbol_rssi", "tssi", "rssi", "tx_antenna", "tx_output_power", "pim")
# every group's pm_config key prefix
PM_GROUP_PREFIXES = tuple(PM_MEASUREMENT_GROUPS)


def _measurement_objects_in_error(err, candidates):
    """Measurement-object names from `candidates` the O-RU named in its rpc-error.

    Searches the error's message and <bad-element> (via describe_rpc_errors) plus
    str(err). Whole-word match so RX_ON_TIME does not also match RX_ON_TIME_C —
    '_' is a word character, so the \\b after RX_ON_TIME never falls inside
    RX_ON_TIME_C.
    """
    text = " ".join(describe_rpc_errors(err)) + " " + str(err)
    return [obj for obj in candidates if re.search(rf"\b{re.escape(obj)}\b", text)]


def _edit_dropping_rejected(edit, objects):
    """Run edit(objects), dropping the objects each rpc-error names, until it is accepted.

    Returns (objects, dropped), or None when the role skips the write. An
    rpc-error that names none of the objects propagates.
    """
    dropped: list = []
    while objects:
        try:
            if not edit(objects):
                return None
            break
        except rpc_ops.RPCError as err:
            rejected = _measurement_objects_in_error(err, sorted(set(objects)))
            if not rejected:
                raise
            dropped.extend(rejected)
            objects = [obj for obj in objects if obj not in rejected]
            logging.info("O-RU rejected PM measurement object(s) %s; retrying without them", rejected)
    return objects, dropped


def parse_ru_info(hardware_data, operations_data, sync_state=None):
    """Flatten the O-RU information of the O-RAN WG4 M-plane specification, clause 15.1.

    hardware_data and operations_data are the parsed ietf-hardware and
    o-ran-operations operational-info replies. The O-RU is the hardware
    component carrying the o-ran-hardware product-code (mandatory on the
    O-RAN-RADIO component); without one the hardware leaves are None rather
    than another component's. Absent leaves are None, and so is
    restart_datetime in FREERUN, where the O-RU may report an invalid one.
    """
    components = ensure_list((hardware_data.get("hardware") or {}).get("component"))
    radio: dict = next((item for item in components if item.get("product-code")), {})
    operational_info = operations_data.get("operational-info") or {}
    declarations = operational_info.get("declarations") or {}
    operational_state = operational_info.get("operational-state") or {}
    return {
        "mfg_name": radio.get("mfg-name"),
        "model_name": radio.get("model-name"),
        "serial_num": radio.get("serial-num"),
        "software_rev": radio.get("software-rev"),
        "product_code": radio.get("product-code"),
        "ru_instance_id": declarations.get("ru-instance-id"),
        "supported_mplane_version": declarations.get("supported-mplane-version"),
        "supported_cusplane_version": declarations.get("supported-cusplane-version"),
        "supported_header_mechanism": [
            {"protocol": item.get("protocol"), "protocol_version": item.get("protocol-version")}
            for item in ensure_list(declarations.get("supported-header-mechanism"))
        ],
        "restart_cause": operational_state.get("restart-cause"),
        "restart_datetime": None if sync_state == "FREERUN" else operational_state.get("restart-datetime"),
        "sync_state": sync_state,
    }


class RuConfig:  # pylint: disable=too-many-public-methods,too-many-instance-attributes
    """
    A class for configuring ORAN radio units over NETCONF/Mplane interface.

    This class provides methods to configure various aspects of radio units including
    interfaces, processing elements, endpoints, carriers, and activation states. Write
    methods return True when an edit was sent, False when it was skipped (role or
    unadvertised feature); failures raise.
    """

    def __init__(self, netconf_manager, datastore, role=ROLE_SUDO, supervision_manager=None):
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}, got {role!r}")
        self.role = role
        self.netconf_manager = netconf_manager
        self.datastore = datastore
        # o-ran-supervision watchdog timers are per NETCONF session, held by
        # the session that subscribed to supervision-notifications. When the
        # notification stream lives on a separate session, watchdog resets
        # must be dispatched on THAT session — an O-RU answers resets on any
        # other session with an rpc-error and its timer starves. Everything
        # else stays on netconf_manager.
        self.supervision_manager = supervision_manager or netconf_manager
        # pm_config keys of the PM groups the last configure_perf_measurement skipped
        self.pm_skipped: list = []
        self.operation = "merge"  # 'merge' or 'replace'
        self.dry_run = self.netconf_manager is None
        template_dir = Path(__file__).resolve().parent.parent / "templates" / "mplane"
        self._jinja_env = Environment(loader=FileSystemLoader(str(template_dir)))
        self._namespaces = {
            "urn:ietf:params:xml:ns:netconf:base:1.0": None,
            "urn:o-ran:uplane-conf:1.0": None,
            "urn:o-ran:processing-element:1.0": None,
            "urn:ietf:params:xml:ns:yang:ietf-interfaces": None,
            "urn:o-ran:interfaces:1.0": None,
            "urn:ietf:params:xml:ns:yang:ietf-hardware": None,
            "urn:o-ran:hardware:1.0": None,
            "urn:o-ran:operations:1.0": None,
            "urn:o-ran:sync:1.0": None,
            "urn:o-ran:delay:1.0": None,
            "urn:o-ran:module-cap:1.0": None,
            "urn:ietf:params:xml:ns:yang:ietf-yang-library": None,
            "urn:o-ran:performance-management:1.0": None,
            "urn:o-ran:fm:1.0": None,
        }

    def can_write(self, module) -> bool:
        """Whether the role may write YANG module `module` (O-RAN WG4 M-plane specification, Table 6.5-1).

        sudo writes every module this class touches; hybrid-odu writes
        o-ran-supervision, o-ran-uplane-conf and o-ran-processing-element and
        is read-only on ietf-interfaces (with its o-ran-interfaces augments),
        o-ran-sync and o-ran-performance-management — those come from the
        SMO/NMS in a hybrid deployment.
        """
        return module in WRITABLE_MODULES[self.role]

    def _writable(self, description, module):
        """can_write, logging one INFO line for a write the role may not perform."""
        if self.can_write(module):
            return True
        logging.info(
            "%s: %s is not writable for role %s (O-RAN WG4 M-plane specification, Table 6.5-1); skipped, "
            "expected to be provisioned by the SMO/NMS",
            description,
            module,
            self.role,
        )
        return False

    def _lock(self, target, description):
        """Lock `target` in LOCK_ATTEMPTS attempts, LOCK_RETRY_INTERVAL_S apart while it is lock-denied."""
        for attempt in range(1, LOCK_ATTEMPTS + 1):
            try:
                self.netconf_manager.lock(target=target)
                return
            except rpc_ops.RPCError as e:
                if e.tag != "lock-denied" or attempt == LOCK_ATTEMPTS:
                    for line in describe_rpc_errors(e):
                        logging.error("NETCONF RPC error locking %s for %s: %s", target, description, line)
                    raise
                logging.warning(
                    "The %s datastore is locked by another client; retrying %s in %.0f s (attempt %d of %d)",
                    target,
                    description,
                    LOCK_RETRY_INTERVAL_S,
                    attempt,
                    LOCK_ATTEMPTS,
                )
                time.sleep(LOCK_RETRY_INTERVAL_S)
            except _FAILURES as e:
                logging.error("Error locking %s for %s: %s", target, description, e)
                raise

    def edit_config(self, xml_request, description="XML config"):
        """Push one edit-config to the O-RU (O-RAN WG4 M-plane specification, clauses 9.1.5 and 9.1.6).

        Running is locked first (see _lock). When the O-RU advertises
        :candidate, candidate is locked next, the edit goes to candidate and
        is committed; otherwise it goes to running, with rollback-on-error
        when advertised. Both locks follow RFC 6241, Appendix E.1.1: a commit
        fails with in-use while another client holds running. A failed edit
        or commit discards the candidate changes, and the locks are released
        in reverse order either way. A rejected RPC raises the ncclient RPCError
        after its rpc-errors are logged; connection, reply-timeout and
        transport failures are logged once and re-raised. A dry run only logs
        the payload. Not role-gated: the role check happens in
        _set_config_from_template, before rendering.
        """
        logging.info("Editing %s", description)
        logging.debug("%s", xml_request)
        if self.dry_run:
            return
        capabilities = tuple(getattr(self.netconf_manager, "server_capabilities", None) or ())
        candidate = any(cap.startswith(f"{_CAPABILITY_PREFIX}candidate:") for cap in capabilities)
        rollback = any(cap.startswith(f"{_CAPABILITY_PREFIX}rollback-on-error:") for cap in capabilities)
        locked = []
        try:
            for datastore in ("running", "candidate") if candidate else ("running",):
                self._lock(datastore, description)
                locked.append(datastore)
            self._edit_locked(xml_request, description, candidate, rollback)
        finally:
            for datastore in reversed(locked):
                try:
                    self.netconf_manager.unlock(target=datastore)
                except (rpc_ops.RPCError, *_FAILURES) as e:
                    logging.error("Error unlocking %s after %s: %s", datastore, description, e)

    def _edit_locked(self, xml_request, description, candidate, rollback):
        """The edit-config (and commit) of edit_config, the datastores already locked."""
        target = "candidate" if candidate else "running"
        try:
            self.netconf_manager.edit_config(
                config=xml_request,
                format="xml",
                target=target,
                default_operation=self.operation,
                error_option="rollback-on-error" if rollback and not candidate else None,
            )
            if candidate:
                self.netconf_manager.commit()
        except (rpc_ops.RPCError, *_FAILURES) as e:
            if not isinstance(e, rpc_ops.RPCError):
                logging.error("Error editing %s: %s", description, e)
            elif any(getattr(err, "tag", None) == "access-denied" for err in (getattr(e, "errors", None) or [e])):
                # NACM (RFC 8341) refused the write: the account behind self.role lacks
                # the privilege — a role/account misconfiguration, not an O-RU rejection
                logging.error(
                    "NACM denied %s for role %s: %s", description, self.role, "; ".join(describe_rpc_errors(e))
                )
            else:
                for line in describe_rpc_errors(e):
                    logging.error("NETCONF RPC error editing %s: %s", description, line)
            if candidate:
                # a modified candidate cannot be locked again (RFC 6241, clause 7.5)
                try:
                    self.netconf_manager.discard_changes()
                except (rpc_ops.RPCError, *_FAILURES) as discard_error:
                    logging.error("Error discarding the candidate changes of %s: %s", description, discard_error)
            raise

    def set_full_config(self, config_dict, skip_activation=False):
        """Set the complete configuration for the radio unit.

        The endpoint dict may carry explicit tx_endpoints/rx_endpoints/
        prach_endpoints lists ([{name, eaxc_id}]) addressing the O-RU's fixed
        endpoint names, or dl_port_id/ul_port_id/prach_port_id eAxC lists for
        generated names (defaults preserve the legacy 4x4 layout); entry and
        carrier counts follow the resolved endpoints. skip_activation=True
        leaves the carriers inactive so activation can be gated on sync (see
        activate_full_config). Writes the role may not perform are logged and
        skipped (hybrid-odu: the interface step); the rest still applies.
        """
        endpoint_config = config_dict["endpoint"]
        plan = self._resolve_endpoints(endpoint_config)

        self.set_ietf_interfaces(config_dict["interface"])
        self.set_oran_processing_elements(config_dict["processing"])
        self.set_oran_uplane_tx_endpoints(endpoint_config)
        self.set_oran_uplane_rx_endpoints(endpoint_config)
        tx_carrier_config = dict(config_dict["carrier"])
        rx_carrier_config = dict(config_dict["carrier"])
        tx_carrier_config.setdefault("nof_carriers", len(plan["tx"]))
        rx_carrier_config.setdefault("nof_carriers", len(plan["rx"]))
        self.set_oran_uplane_tx_array_carriers(tx_carrier_config)
        self.set_oran_uplane_rx_array_carriers(rx_carrier_config)
        self.set_oran_uplane_low_level_tx_links(endpoint_names=[entry["name"] for entry in plan["tx"]])
        self.set_oran_uplane_low_level_rx_links(
            rx_endpoint_names=[entry["name"] for entry in plan["rx"]],
            prach_endpoint_names=[entry["name"] for entry in plan["prach"]],
        )
        # TDD before activation: patterns are validated when carriers
        # activate and apply only to carriers referencing them. Both steps
        # are optional per config: some firmware manages TDD from its own
        # device configuration and misbehaves on these writes. The pattern
        # itself comes from the tdd section (OCUDU tdd_ul_dl_cfg fields, or
        # raw switching_points for O-RUs whose validated boundaries differ),
        # taken as a complete spec — a pattern is a coherent whole, so the
        # canonical 7d1s2u (6/4/4) default applies only when the section
        # carries no pattern content at all.
        tdd_cfg = config_dict.get("tdd") or {}
        if tdd_cfg.get("pattern_upload", True):
            # binding is the carrier_binding step's job here, so the
            # binding-related keys never reach the pattern push
            excluded = ("pattern_upload", "carrier_binding", "nof_tx_carriers", "nof_rx_carriers")
            pattern_config = {key: value for key, value in tdd_cfg.items() if key not in excluded}
            if not pattern_config.keys() - {"tdd_pattern_id"}:
                pattern_config = {**self._DEFAULT_TDD_PATTERN, **pattern_config}
            self.set_oran_uplane_tdd_pattern(pattern_config)
        if tdd_cfg.get("carrier_binding", True):
            # same id the pattern push above used: the carriers must
            # reference the pattern that was uploaded, not the default
            self.bind_tdd_pattern_to_carriers(
                tdd_pattern_id=tdd_cfg.get("tdd_pattern_id", 1),
                nof_tx_carriers=len(plan["tx"]),
                nof_rx_carriers=len(plan["rx"]),
            )
        if not skip_activation:
            self.activate_full_config(config_dict)

    def activate_full_config(self, config_dict):
        """Apply a full-config dict's activation block to the carriers —
        split out so activation can wait for sync-state LOCKED (a WG4
        activation precondition).

        activation.tolerate_reply_timeout=true downgrades an unanswered
        activation edit from fatal to a warning: some O-RU NETCONF servers
        accept the edit but never reply when carriers are already active, and
        carrier state is asynchronous either way — the array-carriers state
        readback, not the edit reply, is the activation receipt. Returns the
        activation edit's result; False also when the timeout was tolerated.
        """
        plan = self._resolve_endpoints(config_dict["endpoint"])
        activation_config = dict(config_dict["activation"])
        tolerate_timeout = bool(activation_config.pop("tolerate_reply_timeout", False))
        activation_config.setdefault("nof_tx_carriers", len(plan["tx"]))
        activation_config.setdefault("nof_rx_carriers", len(plan["rx"]))
        try:
            return self.set_oran_uplane_carrier_active(activation_config)
        except TimeoutExpiredError:
            if not tolerate_timeout:
                raise
            logging.warning(
                "No reply to the carrier-activation edit within the RPC timeout; "
                "tolerated (activation.tolerate_reply_timeout) — verify via the "
                "array-carriers state readback"
            )
            return False

    def _render_template(self, template_name, **kwargs):
        template = self._jinja_env.get_template(template_name)
        return template.render(**kwargs)

    def _set_config_from_template(self, template_name, description, config_data=None, *, module, **template_kwargs):
        """Render and push a template; False (nothing sent) when the role may not write `module`."""
        if not self._writable(description, module):
            return False
        if config_data is not None:
            template_kwargs["config"] = config_data
        xml_request = self._render_template(template_name, **template_kwargs)
        self.edit_config(xml_request, description)
        return True

    def set_ietf_interfaces(self, ietf_config):
        """Set IETF interfaces configuration."""
        return self._set_config_from_template(
            "ietf_interfaces.xml", "IETF interfaces", interface=ietf_config, module="ietf-interfaces"
        )

    def set_oran_processing_elements(self, proc_config):
        """Set ORAN processing elements configuration."""
        return self._set_config_from_template(
            "oran_processing_elements.xml", "ORAN processing elements", proc_config, module="o-ran-processing-element"
        )

    # Legacy 4x4 fronthaul layout, preserved as the default eAxC assignment
    _DEFAULT_DL_PORT_IDS = (0, 1, 2, 3)
    _DEFAULT_UL_PORT_IDS = (0, 1, 2, 3)
    _DEFAULT_PRACH_PORT_IDS = (6, 7, 8, 9)
    _DEFAULT_PRACH_FRAME_STRUCTURE = 129  # FFT 256 + 30 kHz
    _DEFAULT_PRACH_NUM_PRB = 12

    def _resolve_endpoints(self, endpoint_config):
        """Resolve the tx/rx/prach endpoint groups to {name, eaxc_id} lists.

        Endpoint names are device data — many O-RUs ship fixed static
        endpoints addressable only by their exact names, and those names are
        not always expressible as prefix+index (zero-padded, non-consecutive,
        type-blind). Explicit endpoint.tx_endpoints/rx_endpoints/
        prach_endpoints lists take precedence; otherwise names are generated
        from the port lists and naming prefixes (defaults preserve the legacy
        4x4 layout).
        """
        cfg = endpoint_config or {}
        naming = endpoint_naming(cfg)
        resolved = {}
        for group, explicit_key, ports_key, default_ports, prefix in (
            ("tx", "tx_endpoints", "dl_port_id", self._DEFAULT_DL_PORT_IDS, naming["tx"]),
            ("rx", "rx_endpoints", "ul_port_id", self._DEFAULT_UL_PORT_IDS, naming["rx"]),
            ("prach", "prach_endpoints", "prach_port_id", self._DEFAULT_PRACH_PORT_IDS, naming["prach"]),
        ):
            explicit = cfg.get(explicit_key)
            if explicit is not None:
                resolved[group] = normalize_endpoint_entries(explicit, f"endpoint.{explicit_key}")
            else:
                ports = list(cfg.get(ports_key) or default_ports)
                resolved[group] = [
                    {"name": f"{prefix}{naming['base'] + index}", "eaxc_id": port} for index, port in enumerate(ports)
                ]
        return resolved

    # o-ran-uplane-conf rx-array-carriers n-ta-offset is mandatory (units Tc).
    # 3GPP TS 38.133 Table 7.1.2-2 fixes n-TimingAdvanceOffset at 25600 for
    # FR1 FDD and for FR1 TDD without LTE-NR coexistence; 0 applies to FR1 FDD
    # with LTE-NR coexistence, 39936 to FR1 TDD with LTE-NR coexistence and
    # 13792 to FR2 — override via the carrier config (n_ta_offset).
    _DEFAULT_N_TA_OFFSET_TC = 25600

    def set_oran_uplane_tx_endpoints(self, tx_config):
        """Set ORAN U-plane TX endpoints configuration.

        tx_config may carry an explicit tx_endpoints list ([{name, eaxc_id}])
        addressing the O-RU's fixed endpoint names, or dl_port_id (eAxC ids;
        default 0-3) for generated names — one endpoint is written per entry.
        """
        if tx_config.get("num_prb") is None or tx_config.get("frame_structure") is None:
            raise ValueError("tx endpoint config requires num_prb and frame_structure")
        rendered = dict(tx_config)
        rendered.update(compute_endpoint_numerology(tx_config["frame_structure"], tx_config["num_prb"]))
        rendered["endpoints"] = self._resolve_endpoints(tx_config)["tx"]
        return self._set_config_from_template(
            "oran_uplane_tx_endpoints.xml", "ORAN Uplane Tx endpoints elements", rendered, module="o-ran-uplane-conf"
        )

    def set_oran_uplane_rx_endpoints(self, rx_config):
        """Set ORAN U-plane RX endpoints configuration.

        rx_config may carry explicit rx_endpoints/prach_endpoints lists
        ([{name, eaxc_id}]) addressing the O-RU's fixed endpoint names, or
        ul_port_id (default 0-3) / prach_port_id (default 6-9) for generated
        names; prach_frame_structure and prach_num_prb set the PRACH frame
        parameters — one endpoint is written per entry. PRACH reuses the data
        cp-length and offset: section type 3 carries its own cpLength and freqOffset.
        """
        if rx_config.get("num_prb") is None or rx_config.get("frame_structure") is None:
            raise ValueError("rx endpoint config requires num_prb and frame_structure")
        numerology = compute_endpoint_numerology(rx_config["frame_structure"], rx_config["num_prb"])
        prach_frame_structure = rx_config.get("prach_frame_structure", self._DEFAULT_PRACH_FRAME_STRUCTURE)
        prach_scs = frame_structure_scs(prach_frame_structure)
        plan = self._resolve_endpoints(rx_config)
        rendered = dict(rx_config)
        rendered.update(numerology)
        rendered["endpoints"] = [
            {
                **entry,
                "frame_structure": rx_config["frame_structure"],
                "num_prb": rx_config["num_prb"],
                "scs": numerology["scs"],
                "ul_fft_sampling_offset": 8,
            }
            for entry in plan["rx"]
        ] + [
            {
                **entry,
                "frame_structure": prach_frame_structure,
                "num_prb": rx_config.get("prach_num_prb", self._DEFAULT_PRACH_NUM_PRB),
                "scs": prach_scs,
                "ul_fft_sampling_offset": 0,
            }
            for entry in plan["prach"]
        ]
        return self._set_config_from_template(
            "oran_uplane_rx_endpoints.xml", "ORAN Uplane Rx endpoints elements", rendered, module="o-ran-uplane-conf"
        )

    def set_oran_uplane_tx_array_carriers(self, tx_carrier_config):
        """Set ORAN U-plane TX array carriers configuration (nof_carriers, default 4)."""
        count = int(tx_carrier_config.get("nof_carriers") or len(self._DEFAULT_DL_PORT_IDS))
        rendered = dict(tx_carrier_config)
        rendered["carrier_names"] = [f"Tx-Array-Carrier-{index:02d}" for index in range(count)]
        return self._set_config_from_template(
            "oran_uplane_tx_array_carriers.xml", "ORAN Uplane Tx array carriers", rendered, module="o-ran-uplane-conf"
        )

    def set_oran_uplane_rx_array_carriers(self, rx_carrier_config):
        """Set ORAN U-plane RX array carriers configuration.

        rx_carrier_config may carry nof_carriers (default 4) and n_ta_offset
        in Tc units (default 25600; _DEFAULT_N_TA_OFFSET_TC lists the
        TS 38.133 Table 7.1.2-2 cases).
        """
        count = int(rx_carrier_config.get("nof_carriers") or len(self._DEFAULT_UL_PORT_IDS))
        rendered = dict(rx_carrier_config)
        rendered.setdefault("n_ta_offset", self._DEFAULT_N_TA_OFFSET_TC)
        rendered["carrier_names"] = [f"Rx-Array-Carrier-{index:02d}" for index in range(count)]
        return self._set_config_from_template(
            "oran_uplane_rx_array_carriers.xml", "ORAN Uplane Rx array carriers", rendered, module="o-ran-uplane-conf"
        )

    def set_oran_uplane_low_level_tx_links(self, dl_port_id=None, naming=None, endpoint_names=None):
        """Set ORAN U-plane low level TX links (one per DL endpoint).

        endpoint_names, when given, are the exact endpoint names to link
        (carrier N pairs with the Nth name); otherwise names are generated
        from the naming prefixes over the port count.
        """
        if endpoint_names is None:
            count = len(list(dl_port_id or self._DEFAULT_DL_PORT_IDS))
            naming = naming or endpoint_naming(None)
            endpoint_names = [f"{naming['tx']}{naming['base'] + index}" for index in range(count)]
        links = [
            {
                "name": f"Low-Level-Tx-Links-{index:03d}",
                "carrier": f"Tx-Array-Carrier-{index:02d}",
                "endpoint": endpoint_name,
            }
            for index, endpoint_name in enumerate(endpoint_names)
        ]
        return self._set_config_from_template(
            "oran_uplane_low_level_tx_links.xml",
            "ORAN Uplane low level Tx links",
            {"links": links},
            module="o-ran-uplane-conf",
        )

    def set_oran_uplane_low_level_rx_links(  # pylint: disable=too-many-arguments
        self, ul_port_id=None, prach_port_id=None, *, naming=None, rx_endpoint_names=None, prach_endpoint_names=None
    ):
        """Set ORAN U-plane low level RX links.

        One link per UL endpoint plus one per PRACH endpoint; explicit name
        lists take precedence over generated prefix+index names. PRACH
        endpoints keep the legacy crossed carrier pairing (prach N maps to
        the carrier of its partner in each rx pair).
        """
        naming = naming or endpoint_naming(None)
        if rx_endpoint_names is None:
            rx_count = len(list(ul_port_id or self._DEFAULT_UL_PORT_IDS))
            rx_endpoint_names = [f"{naming['rx']}{naming['base'] + index}" for index in range(rx_count)]
        if prach_endpoint_names is None:
            prach_count = len(list(prach_port_id or self._DEFAULT_PRACH_PORT_IDS))
            prach_endpoint_names = [f"{naming['prach']}{naming['base'] + index}" for index in range(prach_count)]
        rx_count = len(rx_endpoint_names)
        entries = [(f"Rx-Array-Carrier-{index:02d}", name) for index, name in enumerate(rx_endpoint_names)]
        for index, name in enumerate(prach_endpoint_names):
            # crossed pairing; always clamp into the existing carrier range so
            # the rx-array-carrier leafref can never dangle
            partner = index ^ 1
            crossed = partner if partner < rx_count else index % rx_count
            entries.append((f"Rx-Array-Carrier-{crossed:02d}", name))
        links = [
            {"name": f"Low-Level-Rx-Links-{index:03d}", "carrier": carrier, "endpoint": endpoint}
            for index, (carrier, endpoint) in enumerate(entries)
        ]
        return self._set_config_from_template(
            "oran_uplane_low_level_rx_links.xml",
            "ORAN Uplane low level Rx links",
            {"links": links},
            module="o-ran-uplane-conf",
        )

    # Fronthaul reception-window counters (o-ran-pm-rx-windows-stats) activated by default
    _DEFAULT_RX_WINDOW_OBJECTS = (
        "RX_ON_TIME",
        "RX_EARLY",
        "RX_LATE",
        "RX_CORRUPT",
        "RX_DUPL",
        "RX_TOTAL",
        "RX_ON_TIME_C",
        "RX_EARLY_C",
        "RX_LATE_C",
    )
    # pm_config keys of the groups configured before the others were added: an
    # omitted interval stays 60 and the bridge keeps their object-unit at RU
    PM_OBJECT_KEYS = ("rx_window_objects", "transceiver_objects", "tx_objects", "epe_objects")

    def configure_perf_measurement(self, pm_config=None):
        """Configure PM, degrading gracefully around partial O-RU support.

        O-RUs implement only a subset of the o-ran-performance-management
        measurement objects. Each PM_MEASUREMENT_GROUPS group gets its own
        two-phase edit (rx_window_objects defaults to _DEFAULT_RX_WINDOW_OBJECTS).
        On an rpc-error that names configured object(s) they are dropped and the
        rest retried, converging on the objects the O-RU actually supports — so
        no per-RU object list is required. A group rejected without naming an
        object is skipped and the others are still configured. A held datastore
        lock and transport failures propagate. Returns {pm_config key: active
        objects} for the groups left with objects; {} means the O-RU supported
        none or the write was skipped by role. pm_skipped lists the keys of the
        skipped groups.
        """
        pm_config = dict(pm_config or {})
        if "rx_window_objects" not in pm_config:
            pm_config["rx_window_objects"] = list(self._DEFAULT_RX_WINDOW_OBJECTS)
        self.pm_skipped = []
        active: dict = {}
        for prefix, (group, _, _) in PM_MEASUREMENT_GROUPS.items():
            key = f"{prefix}_objects"
            objects = list(pm_config.get(key) or ())
            carriers = None
            if prefix == "symbol_rssi" and objects:
                # measured and activated per rx-array-carrier
                carriers = [
                    carrier["name"] for kind, carrier in self.get_array_carriers() if kind == "rx-array-carriers"
                ]
                if not carriers:
                    logging.info("No rx-array-carriers read from the O-RU; symbol-rssi measurements not configured")
                    self.pm_skipped.append(key)
                    continue
            try:
                result = _edit_dropping_rejected(
                    lambda remaining, prefix=prefix, carriers=carriers: self._set_oran_perf_measurement_group(
                        prefix, remaining, pm_config, carriers
                    ),
                    objects,
                )
            except rpc_ops.RPCError as err:
                if lock_contended(err):
                    raise
                logging.warning("O-RU rejected %s PM measurement object(s) %s; group skipped", group, objects)
                self.pm_skipped.append(key)
                continue
            if result is None:
                return active
            objects, dropped = result
            if objects:
                active[key] = objects
            if dropped:
                logging.warning("O-RU rejected %s PM measurement object(s) %s; active: %s", group, dropped, objects)
        return active

    def _set_oran_perf_measurement_group(self, prefix, objects, pm_config, carriers=None):
        """Configure and activate one PM_MEASUREMENT_GROUPS group (two edits); False when the role may not.

        carriers lists the rx-array-carriers symbol-rssi is configured on.
        """
        group, units, report_info = PM_MEASUREMENT_GROUPS[prefix]
        units = tuple(ensure_list(pm_config.get(f"{prefix}_object_unit"))) or units
        notification_interval = pm_config.get("notification_interval", 60)
        rendered_config = {
            "group": group,
            "objects": objects,
            "object_unit": units[0] if units else None,
            "report_info": pm_config.get(f"{prefix}_report_info") or report_info,
            # an omitted interval is 60 for the PM_OBJECT_KEYS groups, else the notification interval
            "interval": pm_config.get(
                f"{prefix}_interval", 60 if f"{prefix}_objects" in self.PM_OBJECT_KEYS else notification_interval
            ),
            "notification_interval": notification_interval,
        }
        if carriers:
            rendered_config["carriers"] = carriers
            rendered_config["period"] = pm_config.get("symbol_rssi_period")
        if not self._set_config_from_template(
            "oran_perf_measurement_group.xml",
            f"ORAN Performance measurements ({group})",
            rendered_config,
            module="o-ran-performance-management",
        ):
            return False
        return self._set_config_from_template(
            "oran_perf_measurement_group_activate.xml",
            f"ORAN Performance measurement activation ({group})",
            rendered_config,
            module="o-ran-performance-management",
        )

    def get_perf_measurement_config(self, operational=False):
        """The RU's performance-measurement config ({} when unset); operational includes the state data."""
        pm_filter = """<performance-measurement-objects xmlns="urn:o-ran:performance-management:1.0"/>"""
        return (
            self._get_and_print_config(pm_filter, "ORAN Performance measurement config", operational=operational) or {}
        )

    def set_oran_uplane_carrier_active(self, active_config):
        """Set ORAN U-plane carrier activation (nof_tx_carriers/nof_rx_carriers, default 4)."""
        tx_count = int(active_config.get("nof_tx_carriers") or len(self._DEFAULT_DL_PORT_IDS))
        rx_count = int(active_config.get("nof_rx_carriers") or len(self._DEFAULT_UL_PORT_IDS))
        rendered = dict(active_config)
        rendered["tx_carrier_names"] = [f"Tx-Array-Carrier-{index:02d}" for index in range(tx_count)]
        rendered["rx_carrier_names"] = [f"Rx-Array-Carrier-{index:02d}" for index in range(rx_count)]
        return self._set_config_from_template(
            "oran_uplane_carrier_active.xml", "ORAN Uplane carrier active", rendered, module="o-ran-uplane-conf"
        )

    # The canonical 7d1s2u (6 DL / 4 guard / 4 UL special slot) pattern at
    # 30 kHz — the legacy hardcoded template's shape, kept as the default
    # for full-config provisioning and the 7d1s2u convenience method.
    _DEFAULT_TDD_PATTERN = {
        "scs_khz": 30,
        "dl_ul_tx_period": 10,
        "nof_dl_slots": 7,
        "nof_dl_symbols": 6,
        "nof_ul_slots": 2,
        "nof_ul_symbols": 4,
    }

    def set_oran_uplane_tdd_pattern(self, tdd_config):
        """Set a configurable TDD pattern on the O-RU.

        tdd_config mirrors the OCUDU tdd_ul_dl_cfg shape: scs_khz,
        dl_ul_tx_period (slots), nof_dl_slots, nof_dl_symbols, nof_ul_slots,
        nof_ul_symbols, plus an optional tdd_pattern_id (default 1). An
        explicit switching_points list ([{direction, frame_offset[,
        switching_point_id]}], ids all-or-none, else positional) bypasses
        computation entirely — the escape hatch for O-RUs that validate
        boundaries differently than TS 38.211 CP-inclusive symbol edges.
        Returns False without pushing when the O-RU does not advertise
        CONFIGURABLE-TDD-PATTERN-SUPPORTED or the role may not write
        o-ran-uplane-conf; True after a push.
        """
        if not self._is_configurable_tdd_supported():
            logging.info("O-RU does not advertise CONFIGURABLE-TDD-PATTERN-SUPPORTED; skipping TDD pattern")
            return False
        if tdd_config.get("switching_points") is not None:
            switching_points = validate_switching_points(tdd_config["switching_points"])
        else:
            try:
                switching_points = compute_tdd_switching_points(
                    tdd_config["scs_khz"],
                    tdd_config["dl_ul_tx_period"],
                    tdd_config["nof_dl_slots"],
                    nof_dl_symbols=tdd_config.get("nof_dl_symbols", 0),
                    nof_ul_symbols=tdd_config.get("nof_ul_symbols", 0),
                    nof_ul_slots=tdd_config.get("nof_ul_slots"),
                )
            except KeyError as err:
                raise ValueError(
                    f"tdd pattern config requires scs_khz, dl_ul_tx_period and nof_dl_slots (missing {err})"
                ) from err
        if not self._set_config_from_template(
            "oran_uplane_tdd_pattern.xml",
            "ORAN Uplane TDD pattern",
            {"tdd_pattern_id": tdd_config.get("tdd_pattern_id", 1), "switching_points": switching_points},
            module="o-ran-uplane-conf",
        ):
            return False
        if tdd_config.get("nof_tx_carriers") or tdd_config.get("nof_rx_carriers"):
            self.bind_tdd_pattern_to_carriers(
                tdd_pattern_id=tdd_config.get("tdd_pattern_id", 1),
                nof_tx_carriers=tdd_config.get("nof_tx_carriers"),
                nof_rx_carriers=tdd_config.get("nof_rx_carriers"),
            )
        return True

    def _is_configurable_tdd_supported(self):
        """Return True if the O-RU advertises CONFIGURABLE-TDD-PATTERN-SUPPORTED.

        The feature is declared by o-ran-module-cap (o-ran-uplane-conf gates
        its TDD subtree on it via if-feature) and advertised through
        ietf-yang-library. Delegates to get_advertised_features, which reads
        the RFC 8525 yang-library tree with a fallback to the deprecated
        RFC 7895 modules-state layout. Dry runs render everything.
        """
        if self.dry_run:
            return True
        return "CONFIGURABLE-TDD-PATTERN-SUPPORTED" in self.get_advertised_features("o-ran-module-cap")

    def set_oran_uplane_tdd_7d1s2u_slot_6_4_4(self):
        """Set ORAN U-plane TDD to the canonical 7d1s2u (6/4/4) pattern.

        Thin wrapper over set_oran_uplane_tdd_pattern so the pattern has a
        single source of truth; the retired hardcoded template carried the
        same shape with mid-symbol offsets (see compute_tdd_switching_points).
        """
        return self.set_oran_uplane_tdd_pattern(dict(self._DEFAULT_TDD_PATTERN))

    def bind_tdd_pattern_to_carriers(self, tdd_pattern_id=1, nof_tx_carriers=None, nof_rx_carriers=None):
        """Bind a configurable TDD pattern to the tx/rx array carriers.

        Writes the o-ran-uplane-conf configurable-tdd-pattern leafref on every
        carrier that will be activated: pattern validation happens at carrier
        activation, and an unbound pattern is never applied. The leaf exists
        only when the O-RU supports CONFIGURABLE-TDD-PATTERN-SUPPORTED, so this
        self-gates on the advertised feature (like the pattern-upload step) —
        binding an unsupported leafref rpc-error's the edit.
        """
        if not self._is_configurable_tdd_supported():
            logging.info("O-RU does not advertise CONFIGURABLE-TDD-PATTERN-SUPPORTED; skipping TDD carrier binding")
            return False
        tx_count = int(nof_tx_carriers or len(self._DEFAULT_DL_PORT_IDS))
        rx_count = int(nof_rx_carriers or len(self._DEFAULT_UL_PORT_IDS))
        rendered = {
            "tdd_pattern_id": tdd_pattern_id,
            "tx_carrier_names": [f"Tx-Array-Carrier-{index:02d}" for index in range(tx_count)],
            "rx_carrier_names": [f"Rx-Array-Carrier-{index:02d}" for index in range(rx_count)],
        }
        return self._set_config_from_template(
            "oran_uplane_tdd_carrier_binding.xml",
            "ORAN Uplane TDD carrier binding",
            rendered,
            module="o-ran-uplane-conf",
        )

    def get_uplane_config(self):
        """Get U-plane configuration from the radio unit."""
        uplane_filter = """<user-plane-configuration xmlns="urn:o-ran:uplane-conf:1.0"/>"""
        return self._get_and_print_config(uplane_filter, "U-plane configuration")

    def get_processing_elements(self):
        """Get processing elements configuration from the radio unit."""
        processing_filter = """<processing-elements xmlns="urn:o-ran:processing-element:1.0"/>"""
        return self._get_and_print_config(processing_filter, "processing elements")

    def get_ietf_interfaces(self, strict=False):
        """Get IETF interfaces configuration from the radio unit (strict: re-raise read failures)."""
        interfaces_filter = """<interfaces xmlns="urn:ietf:params:xml:ns:yang:ietf-interfaces"/>"""
        return self._get_and_print_config(interfaces_filter, "IETF interfaces", strict=strict)

    def get_ietf_hardware(self, strict=False):
        """Get ietf-hardware data from the radio unit (operational <get>); strict re-raises read failures.

        Operational because mfg-name, serial-num, software-rev and the
        o-ran-hardware product-code are config false.
        """
        hardware_filter = """<hardware xmlns="urn:ietf:params:xml:ns:yang:ietf-hardware"/>"""
        return self._get_and_print_config(hardware_filter, "IETF hardware", operational=True, strict=strict)

    def get_ru_info(self, strict=False):
        """The O-RU information of the O-RAN WG4 M-plane specification, clause 15.1, as parse_ru_info.

        Start-up step 16 (Figure 6.1-1) retrieves it before the O-RU is
        configured. restart_datetime is None in FREERUN: the O-RU may report
        an invalid one and corrects it once synchronized. strict re-raises
        read failures.
        """
        operations_filter = """<operational-info xmlns="urn:o-ran:operations:1.0"/>"""
        operations = self._get_and_print_config(
            operations_filter, "ORAN operational info", operational=True, strict=strict
        )
        return parse_ru_info(
            self.get_ietf_hardware(strict) or {},
            operations or {},
            self.get_sync_status(strict).get("sync_state"),
        )

    def get_oran_sync(self):
        """Get ORAN sync configuration from the radio unit."""
        sync_filter = """<sync xmlns="urn:o-ran:sync:1.0"/>"""
        return self._get_and_print_config(sync_filter, "ORAN sync")

    def get_oran_delay_management(self):
        """Get ORAN delay management data from the radio unit.

        Uses an operational <get>: the ru-delay-profile advertised by the O-RU
        is config false, so it never appears in <get-config> responses.
        """
        delay_filter = """<delay-management xmlns="urn:o-ran:delay:1.0"/>"""
        return self._get_and_print_config(delay_filter, "ORAN delay management", operational=True)

    def get_oran_module_capabilities(self):
        """Get o-ran-module-cap data from the radio unit.

        Uses an operational <get>: ru-capabilities and band-capabilities are
        config-false state advertised by the O-RU.
        """
        cap_filter = """<module-capability xmlns="urn:o-ran:module-cap:1.0"/>"""
        return self._get_and_print_config(cap_filter, "ORAN module capabilities", operational=True)

    def get_yang_library(self, strict=False):
        """Get ietf-yang-library data from the radio unit (operational <get>); strict re-raises read failures."""
        library_filter = """<yang-library xmlns="urn:ietf:params:xml:ns:yang:ietf-yang-library"/>"""
        return self._get_and_print_config(library_filter, "IETF yang library", operational=True, strict=strict)

    def get_module_capabilities_map(self, strict=False):
        """Modules the O-RU advertises via ietf-yang-library, with features.

        Falls back to the deprecated RFC 7895 modules-state layout for O-RUs
        that do not expose the RFC 8525 yang-library tree. Returns {} when
        the RU exposes no yang-library data at all; strict re-raises read
        failures instead of reading them as no data.
        """
        capabilities = parse_module_capabilities((self.get_yang_library(strict) or {}).get("yang-library") or {})
        if not capabilities:
            state_filter = """<modules-state xmlns="urn:ietf:params:xml:ns:yang:ietf-yang-library"/>"""
            data = self._get_and_print_config(
                state_filter, "yang-library modules-state", operational=True, strict=strict
            )
            capabilities = parse_module_capabilities((data or {}).get("modules-state") or {})
        return capabilities

    def get_advertised_features(self, module_name):
        """Feature names the O-RU advertises for module_name via ietf-yang-library.

        Empty set when the module is absent or the RU exposes no yang-library
        data; permissive vs strict treatment is the caller's decision.
        """
        return self.get_module_capabilities_map().get(module_name, {}).get("features", set())

    def get_active_alarms(self, strict=False):
        """The O-RU's active alarms (o-ran-fm, config false) as parsed dicts; strict re-raises read failures."""
        fm_filter = """<active-alarm-list xmlns="urn:o-ran:fm:1.0"/>"""
        return parse_active_alarms(
            self._get_and_print_config(fm_filter, "ORAN active alarms", operational=True, strict=strict)
        )

    _PTP_PROFILES = ("G_8275_1", "G_8275_2")

    def set_oran_sync_config(self, accepted_clock_classes=None, domain_number=None, ptp_profile=None, gnss_enable=None):
        """Set the O-RU's writable o-ran-sync configuration.

        accepted_clock_classes: iterable of PTP clock classes to accept. Note
        the keyed list is merge-additive: entries are added, existing entries
        remain (remove stale ones explicitly if replacing the set).
        domain_number: PTP domain (uint8; the RU defaults to 24).
        ptp_profile: G_8275_1 or G_8275_2, validated client-side because the
        server's enum rejection carries no machine-readable error path.
        gnss_enable: True/False, only for RUs advertising the GNSS feature.
        """
        if ptp_profile is not None and ptp_profile not in self._PTP_PROFILES:
            raise ValueError(f"ptp_profile must be one of {self._PTP_PROFILES}, got {ptp_profile!r}")
        sync_config = {
            "accepted_clock_classes": list(accepted_clock_classes or ()),
            "domain_number": domain_number,
            "ptp_profile": ptp_profile,
            "gnss_enable": gnss_enable,
        }
        return self._set_config_from_template(
            "oran_sync_config.xml", "ORAN sync configuration", sync_config, module="o-ran-sync"
        )

    def get_sync_status(self, strict=False):
        """Get the O-RU's sync-status (config false) with graceful absence.

        None-valued fields / empty reference list when the RU exposes no
        synchronization state (a simulated RU may never populate it); strict=True
        re-raises retrieval failures so a dead session is not mistaken for a
        not-yet-synchronized O-RU.
        """
        status_filter = """<sync xmlns="urn:o-ran:sync:1.0"><sync-status/></sync>"""
        data = self._get_and_print_config(status_filter, "ORAN sync status", operational=True, strict=strict) or {}
        status = (data.get("sync") or {}).get("sync-status") or {}
        return {
            "sync_state": status.get("sync-state"),
            "time_error": status.get("time-error"),
            "frequency_error": status.get("frequency-error"),
            "supported_reference_types": [
                item.get("item") for item in ensure_list(status.get("supported-reference-types")) if item.get("item")
            ],
        }

    def get_array_carriers(self, strict=False):
        """(group, carrier) for every tx/rx-array-carrier in the operational datastore (config + state)."""
        carrier_filter = (
            '<user-plane-configuration xmlns="urn:o-ran:uplane-conf:1.0">'
            "<tx-array-carriers/><rx-array-carriers/></user-plane-configuration>"
        )
        data = (
            self._get_and_print_config(carrier_filter, "ORAN array-carriers state", operational=True, strict=strict)
            or {}
        )
        uplane = data.get("user-plane-configuration") or {}
        return [
            (group, carrier)
            for group in ("tx-array-carriers", "rx-array-carriers")
            for carrier in ensure_list(uplane.get(group))
            if carrier.get("name")
        ]

    def get_array_carriers_state(self, strict=False):
        """Read tx/rx-array-carriers state — the carrier activation receipt.

        Returns {carrier-name: state} from the operational datastore (state
        is DISABLED/BUSY/READY per o-ran-uplane-conf); empty when the O-RU
        exposes no carriers. strict=True re-raises retrieval failures so a
        dead session is not mistaken for a carrier-less O-RU.
        """
        return {carrier["name"]: carrier.get("state") for _, carrier in self.get_array_carriers(strict)}

    def set_array_carriers_active(self, active, strict=True):
        """Set the active leaf (INACTIVE, SLEEP or ACTIVE) of every exposed carrier not already at it.

        Returns True when every carrier is now at it (an edit was sent, or none was needed), False
        when nothing was sent because the role may not write o-ran-uplane-conf. A SLEEP carrier
        only accepts a change to ACTIVE, so carriers already at the wanted value are left out of
        the edit.
        """
        pending = [
            (group, carrier["name"])
            for group, carrier in self.get_array_carriers(strict)
            if carrier.get("active") != active
        ]
        if not pending:
            return True
        rendered = {
            "state": active,
            "tx_carrier_names": [name for group, name in pending if group == "tx-array-carriers"],
            "rx_carrier_names": [name for group, name in pending if group == "rx-array-carriers"],
        }
        return self._set_config_from_template(
            "oran_uplane_carrier_active.xml", f"ORAN Uplane carriers {active}", rendered, module="o-ran-uplane-conf"
        )

    def wait_for_carriers_ready(self, timeout_s=120, poll_interval_s=5, strict=False, target="READY"):
        """Poll array-carriers state until every carrier reports target (READY by default).

        The carrier state machine is asynchronous (DISABLED -> BUSY -> READY);
        an accepted activation edit is only an attempt — this readback is the
        confirmation. Returns the final {carrier-name: state} map either way;
        the caller judges completeness (empty means the O-RU exposed none).
        strict is forwarded to the state read so a dead session raises instead
        of reading as carrier-less.
        """
        deadline = time.monotonic() + timeout_s
        while True:
            states = self.get_array_carriers_state(strict=strict)
            if states and all(state == target for state in states.values()):
                return states
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return states
            time.sleep(min(poll_interval_s, remaining))

    def wait_for_sync_locked(self, timeout_s=300, poll_interval_s=5):
        """Poll sync-status until the O-RU reports LOCKED.

        Carrier activation requires a synchronized O-RU (an activation
        precondition of the O-RAN WG4 M-plane specification); synchronization
        itself is not configured here — many O-RUs expose o-ran-sync as
        read-only. Returns True once
        sync-state is LOCKED, False on timeout or when the RU exposes no
        synchronization state at all.
        """
        deadline = time.monotonic() + timeout_s
        while True:
            state = self.get_sync_status().get("sync_state")
            if state == "LOCKED":
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logging.warning("O-RU sync-state is %s after %ss; not LOCKED", state, timeout_s)
                return False
            time.sleep(min(poll_interval_s, remaining))

    def get_full_config(self, transport_delays_ns=None, endpoint_config=None):
        """Get the complete configuration from the radio unit.

        transport_delays_ns: optional dict with t12_min_ns/t12_max_ns/
        t34_min_ns/t34_max_ns fronthaul transport delay bounds used when
        deriving the DU timing windows from the O-RU delay profile.
        endpoint_config: optional operator endpoint declarations (explicit
        prach_endpoints/rx_endpoints name lists or naming prefixes) used to
        classify the O-RU's rx endpoints when deriving the DU config —
        required for O-RUs whose names do not reveal PRACH.
        """
        if not self.dry_run:
            uplane_data = self.get_uplane_config() or {}
            processing_data = self.get_processing_elements() or {}
            interfaces_data = self.get_ietf_interfaces() or {}
            delay_data: dict = {}
            if "o-ran-delay-management" in self.get_module_capabilities_map():
                delay_data = self.get_oran_delay_management() or {}
            else:
                logging.info("O-RU does not advertise o-ran-delay-management; DU timing windows are not derived")
            logging.info("O-RU information: %s", self.get_ru_info())
            self.get_oran_sync()

            try:
                ofh_cell, cell_cfg = build_ofh_config(
                    uplane_data.get("user-plane-configuration", {}),
                    processing_data.get("processing-elements", {}),
                    interfaces_data.get("interfaces", {}),
                    endpoint_config=endpoint_config,
                )
                bandwidth_khz, scs_hz = active_carrier_numerology(uplane_data.get("user-plane-configuration", {}))
                du_timing = build_ofh_timing(
                    delay_data.get("delay-management", {}),
                    transport_delays_ns=transport_delays_ns,
                    bandwidth_khz=bandwidth_khz,
                    scs_hz=scs_hz,
                )
                if ofh_cell:
                    print_ofh_config(ofh_cell, cell_cfg, ru_ofh_extra=du_timing)
            except (KeyError, TypeError, ValueError) as err:  # pragma: no cover - defensive
                logging.error("Failed to render OCUDU OFH config snippet: %s", err)

    def _get_and_print_config(self, filter_xml, description, operational=False, strict=False):
        """Fetch a NETCONF subtree, pretty print it and return the parsed dict.

        operational=True uses <get> (config + state data) instead of
        <get-config>; required for config-false data such as ru-delay-profile.
        Retrieval failures — transport errors, ncclient OperationErrors
        (rpc-error, request validation such as with-defaults) and the reply
        timeout, unparsable reply — degrade to {} unless strict=True raises
        them. A dry run has no session and returns {}.
        """
        if self.dry_run:
            logging.debug("Dry run: not reading %s", description)
            return {}
        # RFC 6243: with basic-mode=explicit the server omits default-valued
        # leaves (e.g. tx/rx-array-carriers active) unless report-all is
        # requested — asked for only when the server lists that mode.
        with_defaults = with_defaults_mode(getattr(self.netconf_manager, "server_capabilities", None))
        try:
            if operational:
                result = self.netconf_manager.get(filter=("subtree", filter_xml), with_defaults=with_defaults)
            else:
                result = self.netconf_manager.get_config(
                    source=self.datastore, filter=("subtree", filter_xml), with_defaults=with_defaults
                )
        except (transport_errors.TransportError, OperationError, TimeoutExpiredError) as err:  # pragma: no cover
            if strict:
                raise
            logging.error("Failed to retrieve %s: %s", description, err)
            return {}

        xml_payload = getattr(result, "xml", str(result))
        try:
            logging.debug(xml.dom.minidom.parseString(xml_payload).toprettyxml())
        except ExpatError:  # pragma: no cover - pretty print failure
            logging.error("Failed to pretty print %s payload", description)
            logging.debug(xml_payload)

        try:
            parsed = xmltodict.parse(xml_payload, process_namespaces=True, namespaces=self._namespaces)
        except (ValueError, ExpatError) as err:  # pragma: no cover - parsing failure
            if strict:
                raise OperationError(f"unparsable {description} reply") from err
            logging.debug("Unable to parse %s payload: %s", description, err)
            return {}
        return parsed.get("rpc-reply", {}).get("data", {})

    def reset_supervision_watchdog(self, interval, guard):
        """Send an o-ran-supervision supervision-watchdog-reset RPC on supervision_manager.

        interval maps to supervision-notification-interval, guard to
        guard-timer-overhead. Returns the parsed RPC output as
        {"next_update_at", "error_message"} (None-valued when absent, on a
        dry run, or when the role may not write o-ran-supervision): the
        O-RU may lawfully keep its own timers, reflected in next-update-at
        with error-message saying why.
        """
        result: dict = {"next_update_at": None, "error_message": None}
        if self.dry_run:
            logging.debug("Dry run: not sending supervision-watchdog-reset")
            return result
        if not self.can_write("o-ran-supervision"):
            logging.info(
                "supervision-watchdog-reset: o-ran-supervision is not writable for role %s (O-RAN WG4 M-plane "
                "specification, Table 6.5-1); skipped, the O-RU keeps its own supervision timers",
                self.role,
            )
            return result
        rendered = self._render_template(
            "oran_supervision_watchdog_reset.xml", config={"interval": interval, "guard": guard}
        )
        reply = self.supervision_manager.dispatch(to_ele(rendered))
        logging.debug("supervision-watchdog-reset reply: %s", getattr(reply, "xml", reply))
        reply_xml = getattr(reply, "xml", None)
        if not reply_xml:
            return result
        try:
            root = ET.fromstring(reply_xml)
        except ET.ParseError:
            return result
        for key, leaf in (("next_update_at", "next-update-at"), ("error_message", "error-message")):
            node = root.find(f".//{{urn:o-ran:supervision:1.0}}{leaf}")
            if node is not None and node.text:
                result[key] = node.text.strip()
        return result
