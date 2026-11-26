# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Reverse of the O1 adapter: render a srsRAN gNB/CU/DU YAML config into a NETCONF (3GPP NRM) XML config.

WORK IN PROGRESS -- this module is incomplete and its output should not be relied on yet. The coverage
list below is what has been inverted so far; anything outside it is passed through from the scaffold
untouched, and both the covered set and the interfaces here are still expected to change.

The forward path (netconf_to_yaml) projects a full 3GPP NRM NETCONF tree onto the much
smaller srsRAN YAML config, dropping every YANG-mandatory / structural field (resource ids, DNs,
namespaces, priorityLabel, gNBId, nPNIdentityList, ...). That projection is lossy, so YAML -> XML is
not a clean inverse: the YAML alone cannot reconstruct a config that passes YANG validation.

This module therefore works by *scaffold + overlay + prune*: it starts from a base seed XML (which
already carries every mandatory field) and overwrites only the leaves that the YAML actually carries,
applying the inverse of each forward transform. The result is guaranteed structurally valid because the
seed is, and the seeds under tests/configs/ are the natural scaffolds to use.

The overlay records every leaf it writes, so the seed is then pruned back to what the YAML determines
(see _prune) and the output is the *minimal* config that renders to this YAML, not a whole seed with a
few values swapped: spare cells, endpoints and policies go, as does every extension leaf with no YAML
key behind it. What stays is the 3GPP NRM structure of the surviving objects -- their mandatory
attributes, list keys and DNs -- which the YAML never carries but the config cannot validate without.
Pass minimal=False (--full) to get the whole overlaid seed instead.

Every section is optional on both sides: only the network functions the scaffold provides *and* the
YAML carries are overlaid, so a CU-UP split YAML paired with the CU-UP seed needs no GNBDUFunction at
all -- pick the seed that matches the split. Covered so far:

  - the gNB identity: gnb_id / gnb_id_bit_length onto every function the YAML configures (the
    gnb-id-consistency deviation wants them equal), gnb_du_id, ran_node_name and gnb_cu_up_id onto
    their function
  - GNBDUFunction: NRCellDU standard attributes (sector_id <-> cellLocalId included; every cell
    starts from cell_cfg, and a YAML with no cells list has the one cell cell_cfg describes), all
    ocudu_nrcelldu_* channel/base extensions, the per-cell OFH extension, RRMPolicyRatio (from
    cell_cfg), and the standalone DU's F1 endpoints: f1ap.addrs / bind_addrs -> EP_F1C remote /
    local address, f1u.socket[0].bind_addr -> EP_F1U local address, f1u.bind_port / peer_port -> the
    EP_F1U extension
  - GNBCUCPFunction: the NG-C / E1 / F1-C endpoints, the flat amf.* knobs, and a tracking area's
    tac -> nRTAC, plmn -> pLMNId and tai_slice_support_list -> RRMPolicyRatio members
  - GNBCUUPFunction: the E1 / NG-U / F1-U endpoints (incl. the F1-U GTP-U ports) and test_mode
  - the top-level log, pcap and metrics blocks, and the flat sections in _FLAT_SECTIONS (ru_sdr,
    ru_dummy, hal, remote_control), all routed back to the function extension they came from

cu_cp.mobility is the one section with a matching function that is still not inverted; it and the
top-level sections in _UNINVERTED_SECTIONS (test_mode) are kept as the scaffold has them and reported.
"""

import argparse
import copy
import logging
import sys
from typing import Dict

import xmltodict
import yaml

import seed_check
from netconf_to_yaml import OFH_COMPRESSION_METHODS
from seed_cucp import overlay_cucp
from seed_xml import (
    _bind_addr,
    _ensure_list,
    _merge,
    _overlay_endpoint,
    _scalar_to_text,
    _sd_to_hex,
    _split_plmn,
    _write,
)

_EXT_CONTAINER = "ocudu_nrcelldu_extensions"
_BASE_CONTAINER = "ocudu_nrcelldu_base_extensions"
_OFH_CONTAINER = "ocudu_nrcelldu_ofh_extensions"

# ManagedElement function -> its OCUDU extension container, in the order ConfigManager walks them
# on the forward path: the log block is first-wins in this order, pcap is merged across all of them.
_FUNCTION_EXTENSIONS = (
    ("GNBDUFunction", "ocudu_gnbdufunction_extensions"),
    ("GNBCUCPFunction", "ocudu_gnbcucpfunction_extensions"),
    ("GNBCUUPFunction", "ocudu_gnbcuupfunction_extensions"),
)

# Top-level YAML sections that mirror one OCUDU extension container of a function one-for-one, so the
# inverse is a plain deep-merge onto that container -- no transform, no reshaping. The value is written
# to every function that declares the container: the forward path merges these across functions (or
# takes the last one that carries them), and a single value per YAML key is what reproduces either way.
_FLAT_SECTIONS = {
    "ru_sdr": "ocudu_ru_sdr_extensions",
    "ru_dummy": "ocudu_ru_dummy_extensions",
    "hal": "ocudu_hal_extensions",
    "remote_control": "ocudu_remote_control_extensions",
}

# Top-level identity keys (what extract_top_level_config renders) -> the function attribute each
# comes from. gNBId / gNBIdLength are read off whichever function carries them, so the inverse
# writes them onto every function the YAML configures.
_IDENTITY_KEYS = {
    "gnb_id": (None, "gNBId"),
    "gnb_id_bit_length": (None, "gNBIdLength"),
    "gnb_du_id": ("GNBDUFunction", "gNBDUId"),
    "ran_node_name": ("GNBCUCPFunction", "gNBCUName"),
    "gnb_cu_up_id": ("GNBCUUPFunction", "gNBCUUPId"),
}

# Top-level YAML sections this module knows how to invert; anything else is reported and left alone.
_HANDLED_SECTIONS = (
    ("cells", "ru_ofh", "cell_cfg", "cu_cp", "cu_up", "log", "pcap", "metrics", "f1ap", "f1u", "e2", "test_mode")
    + tuple(_FLAT_SECTIONS)
    + tuple(_IDENTITY_KEYS)
)

# Every function declares ocudu_metrics_extensions, but each with its own periodicity and layer leaves
# (metrics-extensions.yang), so the metrics block is routed leaf by leaf. Leaf names are unique across
# the periodicity and layers containers, so a flat set per function is enough.
_METRICS_COMMON_LEAVES = {
    "enable_json",
    "enable_log",
    "enable_verbose",
    "enable_app_usage",
    "enable_executor",
    "executors_report_period",
    "app_usage_report_period",
}
_METRICS_FUNCTION_LEAVES = {
    "GNBDUFunction": {
        "autostart_stdout_metrics",
        "du_report_period",
        "enable_ru",
        "enable_du_low",
        "enable_sched",
        "enable_mac",
        "enable_rlc",
    },
    "GNBCUCPFunction": {"cu_cp_report_period", "enable_pdcp", "enable_rrc", "enable_ngap"},
    "GNBCUUPFunction": {"cu_up_report_period", "enable_e1ap", "enable_pdcp", "enable_nrup_cu", "skip_cu_up_executor"},
}

# The rest of the top-level YAML sections, mapped to the scaffold node each one is rendered from on the
# forward path (ConfigManager.write_full_config). Minimal pruning cannot trim these against the YAML
# because there is no inverse for them, so it works at whole-node granularity instead: a section the YAML
# carries keeps its node exactly as the scaffold has it, and a section the YAML never mentions is dropped
# like any other redundant subtree. Either way the config still renders back to the YAML it came from.
_UNINVERTED_SECTIONS: Dict[str, str] = {}

# Everything the OCUDU YANG augmentations add is named with this prefix, which is what lets minimal
# pruning tell adapter payload apart from the 3GPP NRM structure it hangs off (see _prune).
_OCUDU_PREFIX = "ocudu_"

# Leaves that are YANG list keys, from the 'key' statements of _3gpp-common-{managed-element,ep-rp},
# _3gpp-nr-nrm-{ep,rrmpolicy,nrcelldu,nrcellcu,nrcellrelation} and _3gpp-5g-common-yang-types: 'id' for
# the objects themselves, 'mcc mnc sd sst' for pLMNInfoList and rRMPolicyMemberList, 'ipAddress vlanId'
# for localAddress, 'idx' for nPNIdentityList/plmnId. A list entry cannot be addressed without its full
# key, so these ride along with a node that survives pruning -- they never keep one alive by themselves.
# Only load-bearing inside the OCUDU extension containers (a keyed list such as sib's si_sched_info),
# since _prune keeps the 3GPP leaves of a surviving object either way.
_LIST_KEYS = frozenset({"id", "mcc", "mnc", "sd", "sst", "idx", "ipAddress", "vlanId"})

# YAML per-cell key -> NETCONF NRCellDU standard attribute name (plain scalar copy).
_STANDARD_ATTRS = {
    "pci": "nRPCI",
    "tac": "nRTAC",
    "dl_arfcn": "arfcnDL",
    "channel_bandwidth_MHz": "bSChannelBwDL",
    "sector_id": "cellLocalId",
}

# YAML per-cell channel key -> ocudu_nrcelldu_extensions sub-container. Note the tdd rename.
_CHANNEL_CONTAINERS = {
    "ssb": "ocudu_nrcelldu_ssb_extensions",
    "prach": "ocudu_nrcelldu_prach_extensions",
    "tdd_ul_dl_cfg": "ocudu_nrcelldu_tdd_extensions",
    "pdsch": "ocudu_nrcelldu_pdsch_extensions",
    "pusch": "ocudu_nrcelldu_pusch_extensions",
    "pucch": "ocudu_nrcelldu_pucch_extensions",
    "csi": "ocudu_nrcelldu_csi_extensions",
    "srs": "ocudu_nrcelldu_srs_extensions",
    "pdcch": "ocudu_nrcelldu_pdcch_extensions",
    "paging": "ocudu_nrcelldu_paging_extensions",
    "drx": "ocudu_nrcelldu_drx_extensions",
    "mac_cell_group": "ocudu_nrcelldu_mac_cell_group_extensions",
    "sib": "ocudu_nrcelldu_sib_extensions",
}


# The gNB's ru_ofh compr_method_* values -> the O-RAN ci-compression-method-def enum; inverse of
# netconf_to_yaml.OFH_COMPRESSION_METHODS.
_OFH_COMPRESSION_ENUMS = {value: enum for enum, value in OFH_COMPRESSION_METHODS.items()}

# What OCUDU uses for an identity key the YAML leaves out (seed_check.OCUDU_DEFAULTS cites the source).
# The attributes are mandatory in the model, so a seed for such a YAML carries these instead of the
# scaffold's values, which would change the config.
_IDENTITY_DEFAULTS = {
    "gnb_id": 411,
    "gnb_id_bit_length": 22,
    "gnb_du_id": 0,
    "ran_node_name": "ocucp01",
    "gnb_cu_up_id": 0,
}


def _overlay_ofh(ext, ofh_cell, written):
    """Overlay a ru_ofh cell onto the cell's OFH extension, inverting the compression transforms."""
    container = ext.setdefault(_OFH_CONTAINER, {})
    for key, value in ofh_cell.items():
        if "compr_method" in key:
            value = _OFH_COMPRESSION_ENUMS.get(value, value)
        elif "static_compr_hdr" in key:
            enabled = value is True or str(value).lower() == "true"
            value = "STATIC" if enabled else "DYNAMIC"
        _merge(container, key, value, written)


def _with_list_ids(value):
    """Number the entries of every list of maps from 1, in YAML order: the sib lists are keyed by an 'id'
    that only orders them (nrcelldu-sib-extensions.yang), which the forward path drops again."""
    if isinstance(value, dict):
        return {key: _with_list_ids(val) for key, val in value.items()}
    if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
        return [dict({"id": index}, **_with_list_ids(item)) for index, item in enumerate(value, start=1)]
    return value


def _with_cell_defaults(yaml_cell):
    """The standard attributes render whether or not the YAML sets them, so a missing one gets the gNB's
    default rather than the scaffold's value (sector_id is filled in by overlay_du)."""
    defaults = {
        key: seed_check.OCUDU_DEFAULTS[("cells", "*", key)]
        for key in ("pci", "dl_arfcn", "channel_bandwidth_MHz", "tac", "plmn")
    }
    return dict(defaults, **yaml_cell)


def _overlay_cell(cell_xml, yaml_cell, ofh_cell, written):
    """Overlay one YAML cell (+ its ru_ofh counterpart) onto a scaffold NRCellDU element in place."""
    attrs = cell_xml.setdefault("attributes", {})
    ext = attrs.setdefault(_EXT_CONTAINER, {})

    yaml_cell = _with_cell_defaults(yaml_cell)
    for yaml_key, value in yaml_cell.items():
        if yaml_key in _STANDARD_ATTRS:
            _write(attrs, _STANDARD_ATTRS[yaml_key], _scalar_to_text(value), written)
        elif yaml_key == "enabled":
            _write(attrs, "administrativeState", "UNLOCKED" if value else "LOCKED", written)
        elif yaml_key == "plmn":
            split = _split_plmn(value)
            if split is None:
                logging.warning(
                    "Cell plmn %r is not an unambiguous string; keeping the scaffold's mcc/mnc. "
                    'Quote the value (e.g. plmn: "00101") to override it.',
                    value,
                )
            elif isinstance(attrs.get("pLMNInfoList"), dict):
                _write(attrs["pLMNInfoList"], "mcc", split[0], written)
                _write(attrs["pLMNInfoList"], "mnc", split[1], written)
        elif yaml_key == "sib":
            _merge(ext, _CHANNEL_CONTAINERS[yaml_key], _with_list_ids(value), written)
        elif yaml_key in _CHANNEL_CONTAINERS:
            _merge(ext, _CHANNEL_CONTAINERS[yaml_key], value, written)
        elif not isinstance(value, (dict, list)):  # leftover scalar -> base extension
            # Only leaves the scaffold already carries, never a new one: the base extension declares just
            # a handful (nof_antennas_dl/ul, common_scs) while a srsRAN cell_cfg holds far more top-level
            # scalars, and libyang rejects the whole config over a leaf the model does not have -- 'band'
            # is the one that bites, since OCUDU derives it from dl_arfcn anyway.
            base = ext.setdefault(_BASE_CONTAINER, {})
            if yaml_key not in base:
                logging.warning("Ignoring per-cell key %r: %s has no such leaf", yaml_key, _BASE_CONTAINER)
                continue
            _write(base, yaml_key, f"KHZ_{value}" if "scs" in yaml_key else _scalar_to_text(value), written)
        else:
            logging.warning("Ignoring unrecognised per-cell key %r", yaml_key)

    if ofh_cell is not None:
        _overlay_ofh(ext, ofh_cell, written)


def _overlay_rrm_policy(rrm_attrs, cell_cfg, written):
    """Overlay cell_cfg onto a single RRMPolicyRatio 'attributes' dict."""
    slicing = (cell_cfg.get("slicing") or [{}])[0]
    sched = slicing.get("sched_cfg", {})
    member = rrm_attrs.setdefault("rRMPolicyMemberList", {})

    split = _split_plmn(cell_cfg.get("plmn"))
    if split is not None and isinstance(member, dict):
        _write(member, "mcc", split[0], written)
        _write(member, "mnc", split[1], written)
    if "sst" in slicing and isinstance(member, dict):
        _write(member, "sst", _scalar_to_text(slicing["sst"]), written)
    if "sd" in slicing and isinstance(member, dict):
        _write(member, "sd", _sd_to_hex(slicing["sd"]), written)
    if "min_prb_policy_ratio" in sched:
        _write(rrm_attrs, "rRMPolicyMinRatio", _scalar_to_text(sched["min_prb_policy_ratio"]), written)
    if "max_prb_policy_ratio" in sched:
        _write(rrm_attrs, "rRMPolicyMaxRatio", _scalar_to_text(sched["max_prb_policy_ratio"]), written)


def _inherit(defaults, cell):
    """A cell's config on top of the defaults: dicts merge key by key, anything else replaces."""
    if isinstance(defaults, dict) and isinstance(cell, dict):
        merged = dict(defaults)
        for key, value in cell.items():
            merged[key] = _inherit(merged[key], value) if key in merged else value
        return merged
    return cell


def sector_ids(cells):
    """Each cell's sector_id as the gNB fills in the missing ones: the next id not taken by an earlier cell
    (apps/units/flexible_o_du/o_du_high/du_high/du_high_config_cli11_schema.cpp:3344 @690d1c25)."""
    ids, next_id = [], 0
    for cell in cells:
        explicit = (cell or {}).get("sector_id")
        if explicit is None:
            ids.append(next_id)
            next_id += 1
        else:
            ids.append(int(explicit))
            next_id = max(next_id, int(explicit) + 1)
    return ids


def _cells_with_defaults(yaml_cfg):
    """The cells as the gNB reads them: every cells entry starts from cell_cfg, and a YAML with no
    cells list has exactly one cell, cell_cfg itself. slicing stays out of the cells: it goes to the
    RRM policies."""
    defaults = {key: value for key, value in (yaml_cfg.get("cell_cfg") or {}).items() if key != "slicing"}
    return [_inherit(defaults, cell or {}) for cell in yaml_cfg.get("cells") or [{}]]


def overlay_du(yaml_cfg, gnbdu, written):
    """Overlay the DU portion of a srsRAN YAML config onto a scaffold GNBDUFunction element, in place."""
    yaml_cells = _cells_with_defaults(yaml_cfg)
    ofh_cells = seed_check.ru_ofh_cells(yaml_cfg.get("ru_ofh"))
    scaffold_cells = _ensure_list(gnbdu.get("NRCellDU"))
    if yaml_cells and not scaffold_cells:
        raise ValueError("scaffold GNBDUFunction has no NRCellDU to overlay onto")

    overlaid = []
    for index, (yaml_cell, sector_id) in enumerate(zip(yaml_cells, sector_ids(yaml_cells))):
        if index < len(scaffold_cells):
            cell_xml = scaffold_cells[index]
        else:  # more cells than the scaffold provides: clone the first as a template
            cell_xml = copy.deepcopy(scaffold_cells[0])
            cell_xml["id"] = f"nrcelldu{index + 1}"
        # cellLocalId renders as sector_id: the gNB's own choice when the YAML has none
        _write(cell_xml.setdefault("attributes", {}), "cellLocalId", str(sector_id), written)
        ofh_cell = ofh_cells[index] if index < len(ofh_cells) else None
        _overlay_cell(cell_xml, yaml_cell, ofh_cell, written)
        overlaid.append(cell_xml)

    # Keep any scaffold cells beyond the YAML's cell count untouched.
    gnbdu["NRCellDU"] = overlaid + scaffold_cells[len(overlaid) :]

    # Only a cell_cfg that carries slicing keeps the RRM policies alive. The forward path renders the
    # whole cell_cfg block -- plmn, tac and the slicing list with its sched_cfg -- out of
    # NRCellDU/RRMPolicyRatio, so overlaying a slice-less cell_cfg would keep a policy the YAML never
    # asked for and render back a default slicing block that was not in it. plmn and tac round-trip
    # through the cell itself either way (pLMNInfoList, nRTAC).
    cell_cfg = yaml_cfg.get("cell_cfg") or {}
    if cell_cfg.get("slicing"):
        if isinstance(gnbdu.get("RRMPolicyRatio"), dict):
            _overlay_rrm_policy(gnbdu["RRMPolicyRatio"].setdefault("attributes", {}), cell_cfg, written)
        for cell_xml in _ensure_list(gnbdu.get("NRCellDU")):
            rrm = cell_xml.get("RRMPolicyRatio")
            if isinstance(rrm, dict):
                _overlay_rrm_policy(rrm.setdefault("attributes", {}), cell_cfg, written)

    _overlay_du_f1(yaml_cfg, gnbdu, written)


def _overlay_du_f1(yaml_cfg, gnbdu, written):
    """Overlay a standalone DU's top-level f1ap / f1u blocks onto EP_F1C / EP_F1U.

    The DU is the F1-C client (the forward path renders f1ap.addrs from EP_F1C remoteAddress and
    f1ap.bind_addrs from its localAddress) and binds F1-U itself (f1u.socket[].bind_addr from EP_F1U
    localAddress, the GTP-U ports from the EP_F1U extension). A gnb/cu YAML has no top-level F1
    blocks: F1 is in-process there.
    """
    f1ap = yaml_cfg.get("f1ap") or {}
    if f1ap:
        _overlay_endpoint(gnbdu, "EP_F1C", written, f1ap.get("bind_addrs"), f1ap.get("addrs"))
        for key in f1ap:
            if key not in ("addrs", "bind_addrs"):
                logging.warning("Ignoring f1ap.%s: the forward path renders addrs and bind_addrs only", key)

    f1u = yaml_cfg.get("f1u") or {}
    if f1u:
        attrs = _overlay_endpoint(gnbdu, "EP_F1U", written, _bind_addr(f1u, "f1u"))
        ports = {key: f1u[key] for key in ("bind_port", "peer_port") if key in f1u}
        if ports and attrs is not None:
            if isinstance(attrs.get("ocudu_ep_f1u_extensions"), dict):
                _merge(attrs, "ocudu_ep_f1u_extensions", ports, written)
            else:
                logging.warning("Scaffold EP_F1U has no ocudu_ep_f1u_extensions; dropping %s", ", ".join(ports))
        for key in f1u:
            if key not in ("socket", "bind_port", "peer_port"):
                logging.warning("Ignoring f1u.%s: the forward path renders socket and the GTP-U ports only", key)


# pylint: disable=too-many-locals,too-many-branches
def overlay_cuup(cu_up, gnbcuup, written, ngu_default_bind="127.0.0.1"):
    """Overlay the cu_up block of a srsRAN YAML config onto a scaffold GNBCUUPFunction element, in place."""
    plmn_list = cu_up.get("plmn_list") or []
    if plmn_list:
        # pLMNInfoList is keyed by mcc/mnc/sd/sst: only the PLMN halves are overlaid, the scaffold
        # keeps its own slice keys. One entry per scaffold entry, in order.
        plmn_infos = _ensure_list((gnbcuup.get("attributes") or {}).get("pLMNInfoList"))
        if not plmn_infos:
            logging.warning("Scaffold GNBCUUPFunction has no pLMNInfoList; dropping cu_up.plmn_list")
        elif len(plmn_list) > len(plmn_infos):
            logging.warning(
                "cu_up.plmn_list has %d entries but the scaffold declares %d pLMNInfoList entries; "
                "only the first %d map onto it",
                len(plmn_list),
                len(plmn_infos),
                len(plmn_infos),
            )
        for plmn_info, plmn in zip(plmn_infos, plmn_list):
            split = _split_plmn(plmn)
            if split is None:
                logging.warning(
                    "cu_up.plmn_list entry %r is not an unambiguous string; keeping the scaffold's mcc/mnc. "
                    'Quote the value (e.g. - "00101") to override it.',
                    plmn,
                )
            else:
                _write(plmn_info, "mcc", split[0], written)
                _write(plmn_info, "mnc", split[1], written)

    e1ap = cu_up.get("e1ap") or {}
    if e1ap:
        # The adapter renders e1ap as a 'gateways' list; a hand-written CU-UP YAML uses the flat form.
        gateway = (e1ap.get("gateways") or [e1ap])[0]
        _overlay_endpoint(gnbcuup, "EP_E1", written, gateway.get("bind_addrs"), gateway.get("addrs"))

    ngu = cu_up.get("ngu") or {}
    if ngu:  # no remoteAddress: the N3/NG-U peer (UPF) is signalled by the core
        bind = _bind_addr(ngu, "ngu") if ngu.get("socket") else ngu_default_bind
        attrs = _overlay_endpoint(gnbcuup, "EP_NgU", written, bind)
        if "no_core" in ngu and attrs is not None:
            attrs.setdefault("ocudu_ep_ngu_extensions", {"@xmlns": "urn:ocudu-gnbcuupfunction-extension:1.0"})
            _merge(attrs, "ocudu_ep_ngu_extensions", {"no_core": ngu["no_core"]}, written)

    f1u = cu_up.get("f1u") or {}
    if f1u:  # no remoteAddress either: the F1-U peer is learned via F1AP signaling
        attrs = _overlay_endpoint(gnbcuup, "EP_F1U", written, _bind_addr(f1u, "f1u"))
        ports = {key: f1u[key] for key in ("bind_port", "peer_port") if key in f1u}
        if ports and attrs is not None:
            # The ports live in an OCUDU extension container, which carries its own namespace: only
            # overlay them when the scaffold already declares it, never invent an unnamespaced one.
            if isinstance(attrs.get("ocudu_ep_f1u_extensions"), dict):
                _merge(attrs, "ocudu_ep_f1u_extensions", ports, written)
            else:
                logging.warning("Scaffold EP_F1U has no ocudu_ep_f1u_extensions; dropping %s", ", ".join(ports))

    test_mode = cu_up.get("test_mode")
    if test_mode:
        ext = gnbcuup.get("ocudu_gnbcuupfunction_extensions")
        if isinstance(ext, dict):
            _merge(ext, "ocudu_gnbcuupfunction_testmode_extensions", test_mode, written)
        else:
            logging.warning("Scaffold GNBCUUPFunction has no extension container; dropping cu_up.test_mode")

    for key in cu_up:
        if key not in ("plmn_list", "e1ap", "ngu", "f1u", "test_mode"):
            logging.warning("Ignoring unrecognised cu_up key %r", key)


def _function_extensions(managed_element):
    """Yield each present function's OCUDU extension container, in forward-path (DU, CU-CP, CU-UP) order."""
    for func_key, ext_key in _FUNCTION_EXTENSIONS:
        function = managed_element.get(func_key)
        if isinstance(function, dict) and isinstance(function.get(ext_key), dict):
            yield function[ext_key]


def _overlay_identity(managed_element, yaml_cfg, functions, written):
    """Overlay the top-level identity keys onto the function attributes they are rendered from.

    `functions` names the functions the YAML configures: gnb_id / gnb_id_bit_length go onto every one
    of them (the forward path reads them off whichever function it finds first, and the
    gnb-id-consistency deviation wants them equal), a function-specific id onto its own function
    only -- and only when the YAML configures that function, so the identity never keeps a function
    alive that the YAML never touched.
    """
    for key, (function, attribute) in _IDENTITY_KEYS.items():
        targets = functions if function is None else [function] if function in functions else []
        if not targets:
            if key in yaml_cfg:
                logging.warning("Ignoring %s: the YAML configures no %s", key, function)
            continue
        value = yaml_cfg.get(key, _IDENTITY_DEFAULTS[key])
        for name in targets:
            node = managed_element.get(name)
            if isinstance(node, dict):
                _write(node.setdefault("attributes", {}), attribute, _scalar_to_text(value), written)


def _overlay_log(managed_element, log_cfg, written):
    """Overlay the top-level log block onto the function extension that carries ocudu_log_extensions.

    The forward path takes the first log extension it finds walking DU -> CU-CP -> CU-UP, so the
    inverse writes back to that same one; if no function declares it, the first extension container
    present gets it.
    """
    target = None
    for ext in _function_extensions(managed_element):
        if "ocudu_log_extensions" in ext:
            target = ext
            break
        if target is None:
            target = ext

    if target is None:
        logging.warning("Scaffold has no function extension container; dropping the log block")
        return
    _merge(target, "ocudu_log_extensions", log_cfg, written)


def _overlay_pcap(managed_element, pcap_cfg, written):
    """Overlay the flat top-level pcap block onto the per-function ocudu_pcap_extensions.

    The forward path flattens <channel><leaf> into '<channel>_<leaf>' and merges the channels of every
    function into one YAML block, so each key is routed back to whichever function declares that
    channel. The longest matching channel name wins, so 'e2ap_cu_up_filename' beats 'e2ap'.
    """
    channels: Dict[str, list] = {}
    for ext in _function_extensions(managed_element):
        for name, channel in (ext.get("ocudu_pcap_extensions") or {}).items():
            if isinstance(channel, dict):
                channels.setdefault(name, []).append(channel)

    for key, value in pcap_cfg.items():
        match = None
        for name in channels:
            if key.startswith(name + "_") and (match is None or len(name) > len(match)):
                match = name
        if match is None:
            logging.warning("Ignoring pcap key %r: the scaffold declares no matching channel", key)
            continue

        leaf = key[len(match) + 1 :]
        text = _scalar_to_text(value)
        if leaf == "enable" and text in ("enable", "disable"):
            # OCUDU takes 'enable'/'disable' for the pcap switches as well as a plain bool, but the YANG
            # leaf is a boolean and libyang rejects anything else.
            text = "true" if text == "enable" else "false"
        for channel in channels[match]:
            _write(channel, leaf, text, written)


def _filter_leaves(block, leaves):
    """Return the part of a nested block whose leaf names are in `leaves`, dropping emptied containers."""
    kept = {}
    for key, value in block.items():
        if isinstance(value, dict):
            sub = _filter_leaves(value, leaves)
            if sub:
                kept[key] = sub
        elif key in leaves:
            kept[key] = value
    return kept


def _overlay_metrics(managed_element, metrics_cfg, written):
    """Overlay the top-level metrics block onto the per-function ocudu_metrics_extensions.

    The forward path merges the metrics of every function into one YAML block, so each leaf goes back
    only to the functions whose YANG declares it: the common leaves to all of them, the rest per
    _METRICS_FUNCTION_LEAVES (enable_pdcp to both CU-CP and CU-UP).
    """
    routed: set = set()
    for func_key, ext_key in _FUNCTION_EXTENSIONS:
        function = managed_element.get(func_key)
        ext = function.get(ext_key) if isinstance(function, dict) else None
        if not isinstance(ext, dict) or not isinstance(ext.get("ocudu_metrics_extensions"), dict):
            continue
        leaves = _METRICS_COMMON_LEAVES | _METRICS_FUNCTION_LEAVES[func_key]
        block = _filter_leaves(metrics_cfg, leaves)
        if block:
            _merge(ext, "ocudu_metrics_extensions", block, written)
            routed |= leaves

    unrouted = []
    stack = [metrics_cfg]
    while stack:
        for key, value in stack.pop().items():
            if isinstance(value, dict):
                stack.append(value)
            elif key not in routed:
                unrouted.append(key)
    if unrouted:
        logging.warning("Scaffold declares no ocudu_metrics_extensions that takes %s; dropping", ", ".join(unrouted))


# e2 leaves that belong to one function each; the rest is the RIC connection (e2-extensions.yang).
_E2_ENABLE = {
    "enable_du_e2": "GNBDUFunction",
    "enable_cu_cp_e2": "GNBCUCPFunction",
    "enable_cu_up_e2": "GNBCUUPFunction",
}


def _overlay_e2(managed_element, e2_cfg, functions, written):
    """Overlay the e2 block: each enable_*_e2 onto its function's ocudu_e2_extensions, the RIC connection
    leaves onto the CU-CP's, or onto the DU's and CU-UP's when the seed has no CU-CP (the YANG 'when' that
    keeps a single copy). Inverse of the plain merge build_template_context does."""
    connection = {key: value for key, value in e2_cfg.items() if key not in _E2_ENABLE}
    connection_targets = ["GNBCUCPFunction"] if "GNBCUCPFunction" in functions else ["GNBDUFunction", "GNBCUUPFunction"]
    for func_key, ext_key in _FUNCTION_EXTENSIONS:
        if func_key not in functions:
            continue
        ext = managed_element.get(func_key, {}).get(ext_key)
        if not isinstance(ext, dict):
            logging.warning("Scaffold %s has no extension container; dropping its e2 leaves", func_key)
            continue
        block = {key: value for key, value in e2_cfg.items() if _E2_ENABLE.get(key) == func_key}
        if func_key in connection_targets:
            block.update(connection)
        if block:
            _merge(ext, "ocudu_e2_extensions", block, written)


def _overlay_test_mode(managed_element, test_mode, written):
    """Overlay the DU's test_mode.test_ue onto ocudu_gnbdufunction_testmode_extensions, switched on."""
    ext = (managed_element.get("GNBDUFunction") or {}).get("ocudu_gnbdufunction_extensions")
    if not isinstance(ext, dict):
        logging.warning("Scaffold has no GNBDUFunction extension container; dropping test_mode")
        return
    test_ue = dict(test_mode.get("test_ue") or {})
    test_ue["enabled"] = True
    _merge(ext, "ocudu_gnbdufunction_testmode_extensions", test_ue, written)
    for key in test_mode:
        if key != "test_ue":
            logging.warning("Ignoring test_mode.%s: the model carries test_mode.test_ue only", key)


def _overlay_common_sections(managed_element, yaml_cfg, written):
    """Overlay the test_mode, log, pcap and metrics blocks; returns the ones the YAML carries."""
    overlaid = []
    for section, overlay_section in (
        ("test_mode", _overlay_test_mode),
        ("log", _overlay_log),
        ("pcap", _overlay_pcap),
        ("metrics", _overlay_metrics),
    ):
        if yaml_cfg.get(section):
            overlay_section(managed_element, yaml_cfg[section], written)
            overlaid.append(section)
    return overlaid


def _overlay_flat_sections(managed_element, yaml_cfg, written):
    """Overlay every _FLAT_SECTIONS block the YAML carries onto the container it mirrors.

    Returns the sections that were overlaid, for the caller's report. A section whose container no
    function declares is dropped rather than invented: the container carries its own namespace, and the
    scaffold is the only thing that knows which function the block belongs to.
    """
    overlaid = []
    for section, container in _FLAT_SECTIONS.items():
        block = yaml_cfg.get(section)
        if not block:
            continue
        targets = [ext for ext in _function_extensions(managed_element) if isinstance(ext.get(container), dict)]
        if not targets:
            logging.warning("Scaffold declares no %s; dropping the %s block", container, section)
            continue
        for ext in targets:
            _merge(ext, container, block, written)
        overlaid.append(section)
    return overlaid


def _holds_write(node, written):
    """True if the overlay wrote anything anywhere under this node."""
    for key, value in node.items():
        if (id(node), key) in written:
            return True
        for entry in value if isinstance(value, list) else [value]:
            if isinstance(entry, dict) and _holds_write(entry, written):
                return True
    return False


def _is_object(value):
    """True for a 3GPP NRM object (an IOC instance), which the models always key by 'id'."""
    for entry in value if isinstance(value, list) else [value]:
        if isinstance(entry, dict) and "id" in entry:
            return True
    return False


def _keep_uninverted(node, keep_nodes, written):
    """Record the nodes feeding YAML sections this module cannot invert, so pruning leaves them intact.

    Marking them as written is exactly the claim being made: the YAML does determine this subtree, just
    not leaf by leaf, so the pruner must treat it as the YAML's own content.
    """
    for key, value in node.items():
        if key in keep_nodes:
            written.add((id(node), key))
        for entry in value if isinstance(value, list) else [value]:
            if isinstance(entry, dict):
                _keep_uninverted(entry, keep_nodes, written)


def _prune(node, written, extension=False):
    """Drop everything the YAML does not determine from a scaffold node, in place.

    The scaffold mixes two kinds of content, so pruning applies two different rules:

    - Inside an OCUDU extension container (and anywhere below it) only the written leaves survive. Those
      containers are pure adapter payload -- every leaf is there to become a YAML key -- so a leaf the
      YAML does not carry is redundant by definition.
    - Everywhere else the 3GPP NRM structure of a surviving object is left intact: its attributes are the
      mandatory leaves, list keys and DNs that the YAML never carries but that the result would not
      validate without. Pruning is per object there -- an object the overlay never wrote into is dropped
      whole, as is any list entry that holds nothing, which is what takes the scaffold's spare cells,
      endpoints and policies out.
    """
    for key in list(node):
        value = node[key]
        if (id(node), key) in written or key.startswith("@") or key in _LIST_KEYS:
            # The YAML's own value (kept whole, rebuilt lists included), a namespace, or a list key.
            # Checked first because a key leaf can be the very thing the YAML determines: EP_*
            # localAddress is keyed by ipAddress, which is exactly where a bind address lands.
            continue

        if not isinstance(value, (dict, list)):
            if extension:
                del node[key]  # extension leaf with no YAML value behind it
            continue

        child_extension = extension or key.startswith(_OCUDU_PREFIX)
        entries = [entry for entry in (value if isinstance(value, list) else [value]) if isinstance(entry, dict)]
        if child_extension or _is_object(value):
            entries = [entry for entry in entries if _holds_write(entry, written)]
            if not entries:
                del node[key]
                continue
            node[key] = entries if isinstance(value, list) else entries[0]
        for entry in entries:
            _prune(entry, written, child_extension)


def overlay(yaml_cfg, scaffold, minimal=True):
    """Overlay a srsRAN YAML config onto a parsed scaffold (xmltodict dict), in place.

    Only the functions the scaffold provides and the YAML carries are touched. A YAML section whose
    function is missing from the scaffold is an error rather than a silent drop -- that means the seed
    does not match the split the YAML was written for.

    With `minimal` (the default) the scaffold is then pruned back to what the YAML actually determines,
    so the result is the smallest config that reproduces this YAML rather than a full seed with a few
    values swapped; `minimal=False` keeps the whole scaffold.
    """
    managed_element = scaffold.get("ManagedElement")
    if not isinstance(managed_element, dict):
        raise ValueError("scaffold has no ManagedElement to overlay onto")

    du_cfg = any(key in yaml_cfg for key in ("cells", "ru_ofh", "cell_cfg"))
    cu_cp = yaml_cfg.get("cu_cp") or {}
    cu_up = yaml_cfg.get("cu_up") or {}
    written: set = set()

    overlaid = []
    if du_cfg:
        gnbdu = managed_element.get("GNBDUFunction")
        if not isinstance(gnbdu, dict):
            raise ValueError("YAML carries a DU config but the scaffold has no ManagedElement/GNBDUFunction")
        overlay_du(yaml_cfg, gnbdu, written)
        overlaid.append("GNBDUFunction")
    if cu_cp:
        gnbcucp = managed_element.get("GNBCUCPFunction")
        if not isinstance(gnbcucp, dict):
            raise ValueError("YAML carries a cu_cp config but the scaffold has no ManagedElement/GNBCUCPFunction")
        gnb_id = (
            int(yaml_cfg.get("gnb_id", _IDENTITY_DEFAULTS["gnb_id"])),
            int(yaml_cfg.get("gnb_id_bit_length", _IDENTITY_DEFAULTS["gnb_id_bit_length"])),
        )
        overlay_cucp(cu_cp, gnbcucp, written, gnb_id, managed_element.get("id", ""))
        overlaid.append("GNBCUCPFunction")
    if cu_up:
        gnbcuup = managed_element.get("GNBCUUPFunction")
        if not isinstance(gnbcuup, dict):
            raise ValueError("YAML carries a cu_up config but the scaffold has no ManagedElement/GNBCUUPFunction")
        overlay_cuup(cu_up, gnbcuup, written, seed_check.default_ngu_bind(yaml_cfg))
        overlaid.append("GNBCUUPFunction")
    overlaid.extend(_overlay_common_sections(managed_element, yaml_cfg, written))
    overlaid.extend(_overlay_flat_sections(managed_element, yaml_cfg, written))
    # Last: every function the seed keeps carries the identity, the YAML's or the gNB's default, since the
    # forward path reads gNBId off whichever function it finds first.
    kept = [key for key, _ in _FUNCTION_EXTENSIONS if _holds_write(managed_element.get(key) or {}, written)]
    _overlay_identity(managed_element, yaml_cfg, kept, written)
    # After the identity too: where the RIC connection leaves go depends on whether the seed keeps a CU-CP.
    if yaml_cfg.get("e2"):
        _overlay_e2(managed_element, yaml_cfg["e2"], kept, written)
        overlaid.append("e2")
    overlaid.extend(key for key in _IDENTITY_KEYS if key in yaml_cfg)

    if not overlaid:
        raise ValueError(f"YAML carries none of the overlayable sections ({', '.join(_HANDLED_SECTIONS)})")
    logging.debug("Overlaid %s", ", ".join(overlaid))

    unhandled = [key for key in yaml_cfg if key not in _HANDLED_SECTIONS]
    if unhandled:
        logging.warning("No overlay for top-level section(s) %s; left as the scaffold has them", ", ".join(unhandled))

    if minimal:
        keep_nodes = {_UNINVERTED_SECTIONS[key] for key in unhandled if key in _UNINVERTED_SECTIONS}
        _keep_uninverted(managed_element, keep_nodes, written)
        _prune(managed_element, written)

    return scaffold


# REUSE-IgnoreStart
_LICENSE_HEADER = (
    "<!--\n"
    "SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited\n"
    "SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors\n"
    "SPDX-License-Identifier: BSD-3-Clause-Open-MPI\n"
    "-->\n"
)
# REUSE-IgnoreEnd
_EDIT_CONFIG_NS = "urn:ietf:params:xml:ns:netconf:base:1.0"


def build_netconf(yaml_cfg, scaffold_xml, edit_config=False, minimal=True):
    """Return a NETCONF XML string built from a YAML config dict and a scaffold XML string."""
    scaffold = xmltodict.parse(scaffold_xml)
    overlay(yaml_cfg, scaffold, minimal=minimal)

    if edit_config:  # wrap in <config> for a netconf edit-config payload
        managed_element = scaffold["ManagedElement"]
        managed_element["@xmlns:nc"] = _EDIT_CONFIG_NS
        scaffold = {"config": {"@xmlns": _EDIT_CONFIG_NS, "ManagedElement": managed_element}}

    body = xmltodict.unparse(scaffold, pretty=True, indent="  ", full_document=False)
    return _LICENSE_HEADER + body + "\n"


# The functions a scaffold carries -> the split (render_config profile) it is the seed of.
_PROFILES = {
    ("GNBCUCPFunction", "GNBCUUPFunction", "GNBDUFunction"): "gnb",
    ("GNBCUCPFunction", "GNBCUUPFunction"): "cu",
    ("GNBCUCPFunction",): "cucp",
    ("GNBCUUPFunction",): "cuup",
    ("GNBDUFunction",): "du",
}


def scaffold_profile(scaffold_xml):
    """The split a scaffold is the seed of, from the functions under its ManagedElement."""
    managed_element = xmltodict.parse(scaffold_xml).get("ManagedElement") or {}
    functions = tuple(sorted(key for key, _ in _FUNCTION_EXTENSIONS if key in managed_element))
    if functions not in _PROFILES:
        raise ValueError(f"cannot tell the split of a scaffold with {', '.join(functions) or 'no functions'}")
    return _PROFILES[functions]


def check_seed(yaml_text, xml, profile):
    """Render the seed back with the adapter's templates and compare it with the YAML it came from."""
    # Imported here: the forward path pulls in the adapter's runtime dependencies (jinja2, ncclient).
    from config_manager import render_yaml  # pylint: disable=import-outside-toplevel
    from render_config import _TEMPLATES, load_raw_config  # pylint: disable=import-outside-toplevel

    rendered = render_yaml(load_raw_config(xml), profile, f"{profile}.yaml", str(_TEMPLATES))
    return seed_check.check(yaml_text, rendered)


def main(argv=None):
    """CLI entry point: overlay a YAML config onto a seed XML and write the result out."""
    parser = argparse.ArgumentParser(description="Render a srsRAN gNB/CU/DU YAML config into a NETCONF XML config.")
    parser.add_argument("-i", "--input", required=True, help="Input srsRAN YAML config file")
    parser.add_argument(
        "-s",
        "--scaffold",
        required=True,
        help="Base seed NETCONF XML (source of the mandatory 3GPP NRM structure) matching the split the YAML "
        "was written for, e.g. tests/configs/du/du_config_1.xml or tests/configs/cuup/cuup_config_1.xml",
    )
    parser.add_argument("-o", "--output", help="Output XML file (default: stdout)")
    parser.add_argument(
        "--edit-config",
        action="store_true",
        help="Wrap the result in <config> for use as a NETCONF edit-config payload",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Emit the whole overlaid scaffold instead of pruning it back to the leaves the YAML determines",
    )
    parser.add_argument(
        "--residual",
        help="Write the keys the seed cannot carry to this file: a partial config of the same shape, to merge "
        "into the config the adapter renders (maps by key, lists by index). Checks the seed like --strict, "
        "but only reports what the round trip gets wrong",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail when rendering the seed back changes a value, drops a list entry or adds a key that is not "
        "OCUDU's own default (the seed would run another config than the YAML describes)",
    )
    parser.add_argument(
        "-p", "--profile", choices=sorted(set(_PROFILES.values())), help="The split (default: from the scaffold)"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log overlay warnings")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s: %(message)s")

    with open(args.input, encoding="utf-8") as handle:
        yaml_text = handle.read()
    yaml_cfg = yaml.safe_load(yaml_text)
    with open(args.scaffold, encoding="utf-8") as handle:
        scaffold_xml = handle.read()

    try:
        profile = args.profile or scaffold_profile(scaffold_xml)
        xml = build_netconf(yaml_cfg, scaffold_xml, edit_config=args.edit_config, minimal=not args.full)
    except ValueError as e:  # scaffold/YAML mismatch: a user error, not a crash
        logging.error("%s", e)
        return 1

    if args.strict or args.residual:
        report = check_seed(yaml_text, xml, profile)
        for error in report.errors:
            logging.error("%s", error)
        for path in report.residual_keys:
            logging.info("Residual: %s", seed_check.show(path))
        logging.info(
            "%d keys in the seed, %d residual, %d wrong",
            len(report.mapped),
            len(report.residual_keys),
            len(report.errors),
        )
        if args.residual:
            with open(args.residual, mode="w", encoding="utf-8") as handle:
                yaml.safe_dump(report.residual, handle, sort_keys=False)
        if args.strict and report.errors:
            return 1

    if args.output:
        with open(args.output, mode="w", encoding="utf-8") as handle:
            handle.write(xml)
    else:
        sys.stdout.write(xml)
    return 0


if __name__ == "__main__":
    sys.exit(main())
