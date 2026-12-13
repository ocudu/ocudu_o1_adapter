# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Provision-on-connect: apply a full O-RU configuration on every session cycle.

Runs as a cycle handler of the persistent M-plane session: once per connect
cycle, after the initial supervision-watchdog reset is answered — including
every reconnect after an O-RU reboot, whose running datastore starts empty
again — the configured full-config dict (interface, processing element,
endpoints, carriers, links, TDD) is re-applied. Edits are merges, so
re-provisioning an already-configured O-RU is idempotent.

Carrier activation is gated on synchronization: WG4 makes a synchronized
O-RU a precondition for carrier activation, and synchronization state is
read-only on many O-RUs — the provisioner polls for sync-state LOCKED up to
a configurable timeout and leaves the carriers inactive (with a warning)
when it never arrives, rather than provoking a guaranteed rejection. A mock
RU exposes no synchronization state at all and therefore stays unactivated,
which is the correct outcome for a radio that cannot transmit. A profile
whose activation state is INACTIVE does not wait for sync at all.

Activation ends with a receipt, not an assumption: carrier state is
asynchronous (DISABLED -> BUSY -> READY per o-ran-uplane-conf), so after the
activation edit the provisioner polls the array-carriers state until every
carrier reports READY (bounded) and logs the resulting {carrier: state} map.
An accepted edit whose carriers never reach READY is a loud warning.

The sync wait can lawfully outlast the o-ran-supervision budget (PTP lock on
a cold boot takes minutes; the budget is notification-interval + guard): the
session keeps the O-RU's watchdog fed on its own schedule while its cycle
handlers run, so the provisioner only waits. rpc-error replies are
alive-but-rejected; any transport failure, on an edit or on the strict sync
read, propagates so the session recycles promptly instead of polling a dead
session for the rest of the timeout.

Under the hybrid-odu role the VLAN interface is the management plane's
(ietf-interfaces is read-only for the O-DU, Table 6.5-1) and the processing
element's transport-flow/interface-name is a leafref into it: the provisioner
binds the element to processing.interface_name when the profile declares it,
else to the l2vlan interface carrying processing.vlan, and waits up to
interface_timeout_s for that interface to exist before pushing anything. A
cycle that never sees it pushes nothing; the next connect cycle tries again.

Each cycle's outcome is recorded in the application state (ru_provision) for
the adapter's /ru/status and /ru/ready endpoints: the phase reached, the last
sync-state read and the carrier receipt. ru_status() turns it, with the
session's own state, into the readiness a DU waits for before streaming: a
supervised session whose carriers are activated and all READY.

Not covered here (deliberately): re-activation after an availability-state
FAULTY episode clears mid-session — carriers deactivated by the O-RU are
re-activated on the next session cycle (an O-RU leaving FAULTY after a
critical fault typically resets, dropping the session), not by watching
alarm clears.
"""

import logging
import re
import time

from ncclient.operations import rpc as rpc_ops

from ofh_config_builder import (
    compute_tdd_switching_points,
    endpoint_naming,
    normalize_endpoint_entries,
    validate_switching_points,
)
from ru_config import PM_GROUP_PREFIXES, PM_MEASUREMENT_GROUPS, PM_REPORT_INFO_GROUPS, RuConfig
from xml_utils import ensure_list, lock_contended, LOCK_DENIED_RETRY_S

# ru_provision phases. A transport failure leaves PROVISIONING standing: the
# session recycles and the next connect cycle starts over.
PHASE_NOT_PROVISIONED = "NOT_PROVISIONED"  # no connect cycle has provisioned yet (the AppState default)
PHASE_PROVISIONING = "PROVISIONING"  # this cycle's provisioning is running
PHASE_INTERFACE_PENDING = "INTERFACE_PENDING"  # hybrid-odu: the VLAN interface never appeared; nothing pushed
PHASE_INACTIVE = "INACTIVE"  # provisioned, carriers written INACTIVE by the profile
PHASE_SYNC_NOT_LOCKED = "SYNC_NOT_LOCKED"  # provisioned, carriers left inactive: no sync-state LOCKED in time
PHASE_CARRIERS_NOT_READY = "CARRIERS_NOT_READY"  # activated, not every carrier READY in time
PHASE_ACTIVE = "ACTIVE"  # activated, every carrier READY
PHASE_ENERGY_SAVING = "ENERGY_SAVING"  # provisioned, carriers held down on purpose while every cell is off
PHASE_REJECTED = "REJECTED"  # the O-RU rejected an edit or a strict read (rpc-error)
PHASE_LOCK_DENIED = "LOCK_DENIED"  # another client held the datastore locked; retried in this cycle


def ru_status(session_state, ru_provision, provisioning, ru_info=None):
    """The O-RU's readiness as the adapter reports it, from the session's
    state and the provisioner's outcome, with the O-RU information
    (record_ru_info) read on this connect cycle.

    Ready means the M-plane session is SUPERVISED and, when the adapter
    provisions the O-RU, this cycle activated the carriers and every one of
    them reported READY. Without --ru_provision_config the carriers are not
    the adapter's, so a supervised session is ready. Carriers held down for
    energy saving count as ready: the O-RU is provisioned, and a DU waiting on
    it must still start so that its cells can be switched back on.
    """
    session = session_state.get("ru_mplane_state", "DISCONNECTED")
    supervised = session == "SUPERVISED"
    ready = supervised and (not provisioning or ru_provision.get("phase") in (PHASE_ACTIVE, PHASE_ENERGY_SAVING))
    return {
        "session": session,
        "provisioning": dict(ru_provision) if provisioning else None,
        "ready": ready,
        "ru_info": dict(ru_info) if ru_info else None,
    }


def record_ru_info(app_state):
    """A cycle handler storing the O-RU information (RuConfig.get_ru_info) in app_state.ru_info.

    Registered first on the cycle seam: start-up step 16 of the O-RAN WG4
    M-plane specification (Figure 6.1-1) retrieves the O-RU information
    before the O-RU is configured. Reads are not strict, so an O-RU that
    lacks a module reports None fields instead of recycling the session.
    """
    return lambda ru_config: store_ru_info(app_state, ru_config)


def store_ru_info(app_state, ru_config):
    """Read the O-RU information into app_state.ru_info, logging it and a watchdog restart."""
    info = ru_config.get_ru_info()
    app_state.ru_info = info
    logging.info("O-RU information: %s", info)
    if info.get("restart_cause") == "SUPERVISION-WATCHDOG":
        logging.warning(
            "O-RU last restarted at %s because its supervision watchdog expired", info.get("restart_datetime")
        )


class RuProvisioner:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """Apply a full-config dict to the O-RU on each connect cycle."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        provision_config,
        sync_timeout_s=300,
        sync_poll_s=5,
        *,
        carrier_ready_timeout_s=120,
        interface_timeout_s=300,
        config_wait_timeout_s=60,
        app_state=None,
    ):
        self.provision_config = provision_config
        self.sync_timeout_s = sync_timeout_s
        self.sync_poll_s = sync_poll_s
        self.carrier_ready_timeout_s = carrier_ready_timeout_s
        self.interface_timeout_s = interface_timeout_s
        self.config_wait_timeout_s = config_wait_timeout_s
        self._config_wait_until = None  # set on the first cycle: the wait for the NETCONF config runs once
        # where each cycle's outcome is recorded (AppState.ru_provision); None records nothing
        self.app_state = app_state
        self._last_sync_state = None

    def _record(self, phase, carriers=None):
        if self.app_state is None:
            return
        self.app_state.ru_provision = {
            "phase": phase,
            "sync_state": self._last_sync_state,
            "carriers": dict(carriers or {}),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    def provision(self, ru_config):  # pylint: disable=too-many-return-statements
        """Provision the O-RU, activating carriers only once sync is LOCKED.

        Suitable for MplaneSession.register_cycle_handler (registered right
        after record_ru_info, so the base configuration exists before anything
        else on the cycle seam touches the O-RU). NETCONF transport failures propagate and
        recycle the session; an rpc-error reply is alive-but-rejected (an
        unsupported optional leaf, a NACM deny, a name mismatch, a strict read
        the O-RU refuses) and does NOT recycle — the reconnect would re-push
        the identical config and re-fail forever, starving supervision. It is
        logged loudly and the session is left supervised; the next connect
        cycle re-provisions. A datastore another client still holds locked
        after edit_config's lock attempts is not a rejection: the phase is
        LOCK_DENIED and LOCK_DENIED_RETRY_S is returned, so the session
        provisions again after that wait (see register_cycle_handler).
        """
        self._last_sync_state = None
        self._record(PHASE_PROVISIONING)
        try:
            held = self._wait_for_energy_saving_state(ru_config)
            if held and self._keep_held_carriers_down(ru_config):
                return None
            config = self._resolve_interface(ru_config)
            if config is None:
                self._record(PHASE_INTERFACE_PENDING)
                return None
            ru_config.set_full_config(config, skip_activation=True)
            if held:
                logging.info("O-RU provisioned; carriers left inactive for energy saving")
                self._record(PHASE_ENERGY_SAVING)
                return None
            if self._activation_state() != "ACTIVE":
                # the carriers are deliberately left down: no sync
                # precondition, no receipt to wait for
                ru_config.activate_full_config(config)
                logging.info("O-RU provisioned; carriers written INACTIVE by configuration")
                self._record(PHASE_INACTIVE)
                return None
            if not self._wait_for_sync_locked(ru_config):
                logging.warning(
                    "O-RU not sync-LOCKED within %ss; provisioned but carriers left inactive", self.sync_timeout_s
                )
                self._record(PHASE_SYNC_NOT_LOCKED)
                return None
            if self.app_state is not None:
                # an O-RU corrects restart-datetime once synchronized (o-ran-operations, revision 2026-07-02)
                store_ru_info(self.app_state, ru_config)
            ru_config.activate_full_config(config)
            states = self._wait_for_carriers_ready(ru_config)
            receipt = ", ".join(f"{name}={state}" for name, state in sorted(states.items())) or "none exposed"
            if states and all(state == "READY" for state in states.values()):
                logging.info("O-RU provisioned; carrier activation receipt: %s", receipt)
                self._record(PHASE_ACTIVE, states)
            else:
                logging.warning(
                    "Carriers not all READY within %ss of activation: %s", self.carrier_ready_timeout_s, receipt
                )
                self._record(PHASE_CARRIERS_NOT_READY, states)
        except rpc_ops.RPCError as err:
            if lock_contended(err):
                logging.warning(
                    "Another client holds the O-RU datastore locked; provisioning again in %.0f s", LOCK_DENIED_RETRY_S
                )
                self._record(PHASE_LOCK_DENIED)
                return LOCK_DENIED_RETRY_S
            # edit_config already logged the per-node NETCONF error detail; do
            # not re-raise — recycling on a rejected edit is a guaranteed
            # infinite loop that takes the whole M-plane session down with it.
            logging.error(
                "O-RU rejected a provisioning edit or read; leaving the session supervised rather than "
                "recycling (a reconnect would re-push and re-fail); the next connect cycle re-provisions. "
                "Detail: %s",
                err,
            )
            self._record(PHASE_REJECTED)
        return None

    def _wait_for_energy_saving_state(self, ru_config):
        """Return whether the O-RU carriers are held down for energy saving.

        Adapter start: until the energy-saving state is read, provisioning could wake carriers
        that are down for it. Only the first cycle waits, for at most config_wait_timeout_s.
        The session feeds supervision meanwhile; a dead one recycles.
        """
        if self._config_wait_until is None:
            self._config_wait_until = time.monotonic() + self.config_wait_timeout_s
            if self.app_state is not None and self.app_state.ru_carriers_held is None:
                logging.info("Waiting for the NETCONF config before provisioning: the cells may be energy saving")
        while self.app_state is not None and self.app_state.ru_carriers_held is None:
            if not ru_config.netconf_manager.connected:
                raise ConnectionError("M-plane session closed while waiting for the NETCONF config")
            if time.monotonic() >= self._config_wait_until:
                # A serving cell must not stay without carriers for the whole outage. Carriers woken
                # here go back down once the config arrives (ConfigManager._reapply_energy_saving).
                logging.warning(
                    "No NETCONF config within %ss; provisioning without the energy-saving state",
                    self.config_wait_timeout_s,
                )
                break
            time.sleep(1)
        return self.app_state is not None and bool(self.app_state.ru_carriers_held)

    def _keep_held_carriers_down(self, ru_config):
        """Skip provisioning if the O-RU still has its held carriers; return whether the cycle is done.

        The O-RU kept its configuration (a reconnect, or a reboot from a persisted startup
        datastore), and a SLEEP carrier would reject the carrier edits anyway. Only carriers
        restored ACTIVE are put down again. An O-RU that lost its carriers (a reboot without a
        persisted datastore) is not done: provision() pushes the config without activating it.
        """
        carriers = [carrier for _, carrier in ru_config.get_array_carriers(strict=True)]
        if not carriers:
            return False
        if any(carrier.get("active") == "ACTIVE" for carrier in carriers):
            logging.warning("O-RU carriers came back ACTIVE while held for energy saving; deactivating")
            ru_config.set_array_carriers_active("INACTIVE")
        logging.info("O-RU carriers held down for energy saving; provisioning skipped")
        self._record(PHASE_ENERGY_SAVING, ru_config.get_array_carriers_state(strict=True))
        return True

    def _resolve_interface(self, ru_config):
        """The config to push this cycle, its processing element bound to the VLAN interface.

        sudo creates that interface itself (uc-vlan<vlan> from the interface
        section, or processing.interface_name). hybrid-odu is read-only on
        ietf-interfaces (Table 6.5-1): the interface is the management
        plane's and transport-flow/interface-name is a leafref into it, so
        the name is processing.interface_name when declared, else the l2vlan
        interface carrying processing.vlan, and the cycle waits up to
        interface_timeout_s for it to exist. None when
        it never appeared: logged, nothing pushed, the next connect cycle
        tries again (the O-RU would reject the element and stop the cycle
        there anyway).
        """
        if ru_config.can_write("ietf-interfaces"):
            return self.provision_config
        processing = self.provision_config["processing"]
        declared = processing.get("interface_name")
        vlan = str(processing["vlan"])
        deadline = time.monotonic() + self.interface_timeout_s
        while True:
            name = self._find_vlan_interface(ru_config, declared, vlan)
            if name is not None:
                logging.info("Processing element bound to the management plane's interface %s (VLAN %s)", name, vlan)
                return {**self.provision_config, "processing": {**processing, "interface_name": name}}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logging.warning(
                    "O-RU has no %s yet (the management plane creates it for the hybrid-odu role); "
                    "waited %ss, provisioning deferred to the next connect cycle",
                    f"interface {declared}" if declared else f"l2vlan interface for VLAN {vlan}",
                    self.interface_timeout_s,
                )
                return None
            time.sleep(min(self.sync_poll_s, remaining))

    @staticmethod
    def _find_vlan_interface(ru_config, declared, vlan):
        """Name of the interface the processing element should reference, or None.

        A strict read: a dead session raises and recycles. Several interfaces
        on the VLAN would be an ambiguous profile — the conventional
        uc-vlan<vlan> wins when present, else the first by name, with a
        warning.
        """
        data = ru_config.get_ietf_interfaces(strict=True) or {}
        entries = [
            entry for entry in ensure_list((data.get("interfaces") or {}).get("interface")) if isinstance(entry, dict)
        ]
        names = [str(entry["name"]) for entry in entries if entry.get("name") is not None]
        if declared is not None:
            return declared if declared in names else None
        candidates = sorted(
            str(entry["name"])
            for entry in entries
            if entry.get("name") is not None and str(entry.get("vlan-id")) == vlan
        )
        if not candidates:
            return None
        if len(candidates) > 1:
            chosen = f"uc-vlan{vlan}" if f"uc-vlan{vlan}" in candidates else candidates[0]
            logging.warning(
                "Several interfaces carry VLAN %s (%s); binding the processing element to %s",
                vlan,
                ", ".join(candidates),
                chosen,
            )
            return chosen
        return candidates[0]

    def _activation_state(self):
        return str((self.provision_config.get("activation") or {}).get("state", "ACTIVE")).upper()

    def _wait_for_sync_locked(self, ru_config):
        """Poll sync-status until LOCKED.

        The strict status read raises on a dead session; the session feeds
        the supervision watchdog while this wait runs.
        """
        deadline = time.monotonic() + self.sync_timeout_s
        while True:
            self._last_sync_state = ru_config.get_sync_status(strict=True).get("sync_state")
            if self._last_sync_state == "LOCKED":
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(self.sync_poll_s, remaining))

    def _wait_for_carriers_ready(self, ru_config):
        """Poll array-carriers state until every carrier is READY.

        The activation edit is only an attempt — carrier state is asynchronous
        (DISABLED -> BUSY -> READY) and this readback is the receipt. Returns
        the final {carrier-name: state} map; the caller judges completeness.
        """
        return ru_config.wait_for_carriers_ready(
            timeout_s=self.carrier_ready_timeout_s, poll_interval_s=self.sync_poll_s, strict=True
        )


# tdd keys that steer the provisioning steps rather than describe a pattern;
# anything else in the section is pattern content (the rule set_full_config
# applies), so a typo there must fail at load rather than on every cycle
_TDD_CONTROL_KEYS = frozenset(
    ("pattern_upload", "carrier_binding", "nof_tx_carriers", "nof_rx_carriers", "tdd_pattern_id")
)

_REQUIRED_LEAVES = {
    "interface": ("ru_mac_addr", "vlan"),
    "processing": ("ru_mac_addr", "du_mac_addr", "vlan"),
    "endpoint": ("num_prb", "frame_structure", "iq_bitwidth", "compression_type"),
    "carrier": ("dl_arfcn", "dl_freq", "ul_arfcn", "ul_freq", "tx_gain", "rf_bandwidth_hz"),
}

_PORT_LIST_KEYS = ("dl_port_id", "ul_port_id", "prach_port_id")


def _require_bool(section, key, where, path):
    """A provisioning switch must be a YAML boolean: a quoted "false" is truthy."""
    value = section.get(key)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"provision config {path}: {where}.{key} must be true or false, not {value!r}")


def _check_sections(config, path):
    """Required sections and leaves; the templates render a missing leaf as an
    empty element the O-RU rejects on every connect cycle."""
    for key, leaves in _REQUIRED_LEAVES.items():
        section = config.get(key)
        if not isinstance(section, dict) or not section:
            raise ValueError(f"provision config {path}: section '{key}' must be a non-empty mapping")
        missing = [leaf for leaf in leaves if section.get(leaf) is None]
        if missing:
            raise ValueError(f"provision config {path}: {key} is missing {', '.join(missing)}")
    # the processing element names the VLAN interface — the one the interface
    # section creates (uc-vlan<vlan>) unless processing.interface_name names
    # the management plane's — and carries the same O-RU MAC address
    name = config["processing"].get("interface_name")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ValueError(f"provision config {path}: processing.interface_name must be a non-empty string")
    # the port's L2 MTU is per deployment (jumbo frames are optional on the fronthaul); the
    # template defaults it, the leaf's own range is o-ran-interfaces' 64..65535
    mtu = config["interface"].get("l2_mtu")
    if mtu is not None and (isinstance(mtu, bool) or not isinstance(mtu, int) or not 64 <= mtu <= 65535):
        raise ValueError(f"provision config {path}: interface.l2_mtu must be an integer in 64..65535, not {mtu!r}")
    for leaf in ("vlan", "ru_mac_addr"):
        if config["interface"][leaf] != config["processing"][leaf]:
            raise ValueError(f"provision config {path}: interface.{leaf} and processing.{leaf} must match")
    for key in _PORT_LIST_KEYS:
        ports = config["endpoint"].get(key)
        if ports is not None and (not isinstance(ports, list) or not all(isinstance(port, int) for port in ports)):
            raise ValueError(f"provision config {path}: endpoint.{key} must be a list of integers")
    tdd = config.get("tdd")
    if tdd is not None and not isinstance(tdd, dict):
        raise ValueError(f"provision config {path}: tdd must be a mapping when present")
    for key in ("pattern_upload", "carrier_binding"):
        _require_bool(tdd or {}, key, "tdd", path)
    pm = config.get("pm")
    if pm is not None and not isinstance(pm, dict):
        raise ValueError(f"provision config {path}: pm must be a mapping when present")
    _check_pm(pm or {}, path)


_PM_OBJECT_KEYS = tuple(f"{prefix}_objects" for prefix in PM_GROUP_PREFIXES)
_PM_MEASUREMENT_INTERVALS = tuple(f"{prefix}_interval" for prefix in PM_GROUP_PREFIXES)
# the object-unit preference of the groups with a choice, and the report-info of PM_REPORT_INFO_GROUPS
_PM_CHOICE_KEYS = (
    *(f"{prefix}_object_unit" for prefix, (_, units, _) in PM_MEASUREMENT_GROUPS.items() if len(units) > 1),
    *(f"{prefix}_report_info" for prefix in PM_REPORT_INFO_GROUPS),
)
_PM_KEYS = (
    *_PM_OBJECT_KEYS,
    *_PM_MEASUREMENT_INTERVALS,
    *_PM_CHOICE_KEYS,
    "symbol_rssi_period",
    "notification_interval",
)
_PM_OBJECT = re.compile(r"[A-Z0-9_]+")
# the object names of the groups other than RuConfig.PM_OBJECT_KEYS may also hold hyphens
_PM_GROUP_OBJECT = re.compile(r"[A-Z0-9_-]+")


def _check_pm(pm, path):
    """The optional pm section: known keys, measurement-object names, positive intervals,
    notification interval not longer than any measurement interval."""
    unknown = sorted(set(pm) - set(_PM_KEYS))
    if unknown:
        raise ValueError(f"provision config {path}: pm has unknown keys {unknown}; known: {list(_PM_KEYS)}")
    for prefix in PM_GROUP_PREFIXES:
        # [] turns a group off; rx_window_objects alone may not be empty, as before
        key = f"{prefix}_objects"
        objects = pm.get(key)
        pattern = _PM_OBJECT if key in RuConfig.PM_OBJECT_KEYS else _PM_GROUP_OBJECT
        if objects is not None and (
            not isinstance(objects, list)
            or (key == "rx_window_objects" and not objects)
            or not all(isinstance(name, str) and pattern.fullmatch(name) for name in objects)
        ):
            raise ValueError(f"provision config {path}: pm.{key} must be a list of object names")
    for key in _PM_CHOICE_KEYS:
        # one name or a list
        if not all(isinstance(name, str) and _PM_GROUP_OBJECT.fullmatch(name) for name in ensure_list(pm.get(key))):
            raise ValueError(f"provision config {path}: pm.{key} must name object-units or report-infos")
    for key in (*_PM_MEASUREMENT_INTERVALS, "symbol_rssi_period", "notification_interval"):
        value = pm.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise ValueError(f"provision config {path}: pm.{key} must be a positive integer, not {value!r}")
    # A notification interval longer than a measurement interval makes the
    # O-RU batch the earlier intervals into the multiple-* lists, which the
    # bridge does not parse; the client defaults stand in for omitted keys
    # (60 for RuConfig.PM_OBJECT_KEYS, else the notification interval).
    notification = pm.get("notification_interval", 60)
    for prefix in PM_GROUP_PREFIXES:
        interval = pm.get(f"{prefix}_interval", 60 if f"{prefix}_objects" in RuConfig.PM_OBJECT_KEYS else notification)
        if notification > interval:
            raise ValueError(
                f"provision config {path}: pm.notification_interval ({notification}) must not exceed "
                f"pm.{prefix}_interval ({interval}); batched earlier intervals would be dropped"
            )


def _normalize_declarations(config, path):
    """Normalize the explicit endpoint/switching-point declarations in place.

    Both are device-facing lists that would otherwise fail on every connect
    cycle; normalizing at load makes a malformed declaration a startup
    error. The generated-name knobs are exercised the same way, and a tdd
    section carrying pattern content is a complete spec (see
    set_full_config), so it is computed once here to prove it coherent.
    """
    try:
        endpoint_naming(config["endpoint"])
    except (TypeError, ValueError) as err:
        raise ValueError(f"provision config {path}: endpoint naming: {err}") from err
    for key in ("tx_endpoints", "rx_endpoints", "prach_endpoints"):
        if config["endpoint"].get(key) is not None:
            try:
                config["endpoint"][key] = normalize_endpoint_entries(config["endpoint"][key], f"endpoint.{key}")
            except ValueError as err:
                raise ValueError(f"provision config {path}: {err}") from err
    tdd = config.get("tdd") or {}
    if tdd.get("switching_points") is not None:
        try:
            tdd["switching_points"] = validate_switching_points(tdd["switching_points"])
        except (TypeError, ValueError) as err:
            raise ValueError(f"provision config {path}: tdd.switching_points: {err}") from err
    elif tdd.keys() - _TDD_CONTROL_KEYS:
        try:
            compute_tdd_switching_points(
                tdd["scs_khz"],
                tdd["dl_ul_tx_period"],
                tdd["nof_dl_slots"],
                nof_dl_symbols=tdd.get("nof_dl_symbols", 0),
                nof_ul_symbols=tdd.get("nof_ul_symbols", 0),
                nof_ul_slots=tdd.get("nof_ul_slots"),
            )
        except KeyError as err:
            raise ValueError(
                f"provision config {path}: tdd pattern needs scs_khz, dl_ul_tx_period and nof_dl_slots "
                f"(missing {err})"
            ) from err
        except (TypeError, ValueError) as err:
            raise ValueError(f"provision config {path}: tdd: {err}") from err


def _check_activation(config, path):
    """Default and validate the activation block in place."""
    activation = config.get("activation") or {}
    if not isinstance(activation, dict):
        raise ValueError(f"provision config {path}: activation must be a mapping")
    # Validate the enum here too — the CLI path enforces choices=(ACTIVE,INACTIVE)
    # via argparse, but a YAML typo would otherwise reach the O-RU as an
    # out-of-range <active> value and get rpc-error'd on every connect cycle.
    state = str(activation.get("state", "ACTIVE")).upper()
    if state not in ("ACTIVE", "INACTIVE"):
        raise ValueError(
            f"provision config {path}: activation.state must be ACTIVE or INACTIVE, not {activation['state']!r}"
        )
    activation["state"] = state
    _require_bool(activation, "tolerate_reply_timeout", "activation", path)
    # Provisioning re-applies activation on every connect cycle and the
    # array-carriers state readback (not the edit reply) is the activation
    # receipt; some O-RUs accept the activation edit but never reply once the
    # carriers are already active. Tolerate a missing reply by default so a
    # benign re-activation cannot recycle the session (a strict readback still
    # catches a genuinely dead one). Set false explicitly to opt out.
    activation.setdefault("tolerate_reply_timeout", True)
    config["activation"] = activation


def load_provision_config(path, loader):
    """Load and validate a full-config YAML for provisioning.

    loader parses the open file (yaml.safe_load; injected so the module has
    no YAML dependency of its own and tests can feed it directly).
    Validation is deliberately fail-fast: every required section and leaf
    must be present, the provisioning switches must be booleans, explicit
    endpoint/switching-point declarations are normalized, and the activation
    block defaults to {"state": "ACTIVE"} — malformed files error at
    startup, not on every connect cycle.
    """
    with open(path, encoding="utf-8") as handle:
        config = loader(handle)
    if not isinstance(config, dict):
        raise ValueError(f"provision config {path} must be a mapping")
    _check_sections(config, path)
    _normalize_declarations(config, path)
    _check_activation(config, path)
    return config
