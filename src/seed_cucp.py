# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""The cu_cp part of yaml_to_netconf: the GNBCUCPFunction endpoints, tracking area, extension leaves and
mobility (the NRCellCU objects and their NRCellRelations)."""

import copy
import logging
from typing import Any, Dict

import seed_check
from seed_xml import _ensure_list, _merge, _overlay_endpoint, _scalar_to_text, _sd_to_hex, _split_plmn, _write

# cu_cp.amf keys that land on EP_NgC itself; the rest of the block mirrors its OCUDU extension.
_AMF_ENDPOINT_KEYS = ("addrs", "bind_addrs", "supported_tracking_areas")


def overlay_cucp(cu_cp, gnbcucp, written, gnb_id=(411, 22), managed_element_id=""):
    """Overlay the cu_cp block of a srsRAN YAML config onto a scaffold GNBCUCPFunction element, in place.

    gnb_id is the (gNBId, gNBIdLength) of the seed, which mobility needs to tell a cell's local id from
    its NR cell id; managed_element_id goes into the DNs mobility writes.
    """
    ext = gnbcucp.get("ocudu_gnbcucpfunction_extensions")
    if cu_cp.get("amf") is not None:
        _overlay_amf(cu_cp["amf"] or {}, gnbcucp, ext, written)

    for section, ep_key in (("e1ap", "EP_E1"), ("f1ap", "EP_F1C")):
        block = cu_cp.get(section) or {}
        if block.get("bind_addrs") is not None:  # the CU-CP terminates E1 and F1-C as a server (bind only)
            _overlay_endpoint(gnbcucp, ep_key, written, block.get("bind_addrs"))

    # The flat cu_cp scalars and the rrc and security blocks mirror the GNBCUCPFunction extension
    # one-for-one (netconf_to_yaml.extract_cucp_config forwards them by shape).
    mirrored = {key: value for key, value in cu_cp.items() if key in ("rrc", "security") or _is_scalar(value)}
    if mirrored:
        if isinstance(ext, dict):
            for key, value in mirrored.items():
                _merge(ext, key, value, written)
        else:
            logging.warning("Scaffold GNBCUCPFunction has no extension container; dropping %s", ", ".join(mirrored))

    if cu_cp.get("mobility"):
        _overlay_mobility(cu_cp["mobility"], gnbcucp, written, gnb_id, managed_element_id)


def _overlay_amf(amf, gnbcucp, ext, written):
    """Overlay cu_cp.amf onto EP_NgC, its OCUDU extension and the tracking area leaves.

    The gNB's own defaults stand in where the YAML leaves an address or the tracking area out: the forward
    path renders them all from EP_NgC, so the scaffold's values would change the config.
    """
    ngc_attrs = _overlay_endpoint(
        gnbcucp,
        "EP_NgC",
        written,
        amf.get("bind_addrs", seed_check.OCUDU_DEFAULTS[("cu_cp", "amf", "bind_addrs")]),
        amf.get("addrs", seed_check.OCUDU_DEFAULTS[("cu_cp", "amf", "addrs")]),
    )
    # Everything else flat under amf (port, bind_interface, no_core, SCTP tuning, timeouts) mirrors the
    # OCUDU EP_NgC extension one-for-one.
    knobs = {key: value for key, value in amf.items() if key not in _AMF_ENDPOINT_KEYS}
    if knobs and ngc_attrs is not None:
        if isinstance(ngc_attrs.get("ocudu_ep_ngc_extensions"), dict):
            _merge(ngc_attrs, "ocudu_ep_ngc_extensions", knobs, written)
        else:
            logging.warning("Scaffold EP_NgC has no ocudu_ep_ngc_extensions; dropping %s", ", ".join(knobs))

    areas = amf.get("supported_tracking_areas") or [{"tac": 7, "plmn_list": [{"plmn": "00101"}]}]
    if len(areas) > 1:
        # The NRM carries a single TAC per CU-CP (the OCUDU nRTAC extension), so extra areas have nowhere
        # to go.
        logging.warning("cu_cp.amf has %d supported_tracking_areas; only the first one maps on", len(areas))
    _overlay_tracking_area(areas[0], gnbcucp, ext, written)


def _is_scalar(value):
    return not isinstance(value, (dict, list)) and value is not None


# cu_cp.mobility report_configs keys, each a leaf of the report_configs list entry
# (gnbcucpfunction-mobility-extensions.yang report_config_grp); netconf_to_yaml renders the same set.
_MOBILITY_FLAGS = ("trigger_handover_from_measurements", "trigger_cho_on_ue_setup", "cho_timeout_ms")


_MOBILITY_NS = "urn:ocudu-gnbcucpfunction-mobility-extension:1.0"


def _overlay_mobility(mobility, gnbcucp, written, gnb_id, managed_element_id):
    """Overlay cu_cp.mobility: the flags and report configs onto the mobility extension, every cell of this
    gNB onto an NRCellCU (cellLocalId from its NR cell id) with its periodic report config, and every
    neighbour of such a cell onto an NRCellRelation that names the neighbour's NRCellCU.

    Inverse of netconf_to_yaml.extract_cucp_mobility_config. A cell of another gNB has no NRCellCU here and
    is left out (the round-trip check reports it).
    """
    mob_ext = gnbcucp.setdefault("ocudu_gnbcucpfunction_mobility_extensions", {"@xmlns": _MOBILITY_NS})
    for key in _MOBILITY_FLAGS:
        if key in mobility:
            _write(mob_ext, key, _scalar_to_text(mobility[key]), written)
    if mobility.get("report_configs"):
        _merge(mob_ext, "report_configs", mobility["report_configs"], written)

    templates = _ensure_list(gnbcucp.get("NRCellCU"))
    if not templates:
        logging.warning("Scaffold GNBCUCPFunction has no NRCellCU; dropping cu_cp.mobility.cells")
        return
    cells = _MobilityCells(gnbcucp, templates[0], gnb_id, managed_element_id, written)
    _write(gnbcucp, "NRCellCU", cells.build(mobility.get("cells") or []), written)


class _MobilityCells:  # pylint: disable=too-few-public-methods
    """Builds the NRCellCU objects (and their NRCellRelations) of the cu_cp.mobility cells of this gNB."""

    def __init__(
        self, gnbcucp, template, gnb_id, managed_element_id, written
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self._gnb, length = gnb_id
        self._shift = 36 - length
        self._written = written
        self._template = copy.deepcopy(template)
        self._template.pop("NRCellRelation", None)
        self._template.get("attributes", {}).pop("ocudu_nrcellcu_mobility_extensions", None)
        self._relation_template = next(iter(_ensure_list(template.get("NRCellRelation"))), None)
        self._dn_prefix = f"ManagedElement={managed_element_id},GNBCUCPFunction={gnbcucp.get('id')},NRCellCU="
        self._local_ids: Dict[int, int] = {}

    def _local_id(self, nr_cell_id):
        """The cellLocalId of an NR cell id of this gNB, or None for a cell of another gNB."""
        nci = int(str(nr_cell_id), 0)
        if nci >> self._shift != self._gnb:
            return None
        return nci & ((1 << self._shift) - 1)

    def build(self, mobility_cells):
        """The NRCellCU list of the given cu_cp.mobility.cells entries."""
        for cell in mobility_cells:
            local_id = self._local_id(cell.get("nr_cell_id"))
            if local_id is None:
                logging.warning(
                    "cu_cp.mobility cell %s belongs to another gNB; no NRCellCU for it", cell.get("nr_cell_id")
                )
            else:
                self._local_ids[int(str(cell.get("nr_cell_id")), 0)] = local_id
        return [
            self._cell(cell, self._local_ids[int(str(cell.get("nr_cell_id")), 0)])
            for cell in mobility_cells
            if int(str(cell.get("nr_cell_id")), 0) in self._local_ids
        ]

    def _cell(self, cell, local_id):
        node = copy.deepcopy(self._template)
        node["id"] = f"nrcellcu{local_id}"
        attrs = node.setdefault("attributes", {})
        _write(attrs, "cellLocalId", str(local_id), self._written)
        if "periodic_report_cfg_id" in cell:
            ext = {"@xmlns": _MOBILITY_NS, "periodic_report_cfg_id": _scalar_to_text(cell["periodic_report_cfg_id"])}
            _write(attrs, "ocudu_nrcellcu_mobility_extensions", ext, self._written)
        relations = [self._relation(local_id, ncell) for ncell in cell.get("ncells") or []]
        if any(relations):
            node["NRCellRelation"] = [relation for relation in relations if relation]
        return node

    def _relation(self, local_id, ncell):
        target = self._local_ids.get(int(str(ncell.get("nr_cell_id")), 0))
        if target is None:
            logging.warning(
                "cu_cp.mobility neighbour %s is no cell of this gNB; no NRCellRelation", ncell.get("nr_cell_id")
            )
            return None
        relation = copy.deepcopy(self._relation_template) if self._relation_template else {}
        relation["id"] = f"rel-{local_id}-to-{target}"
        attrs = relation.setdefault("attributes", {})
        _write(attrs, "adjacentNRCellRef", f"{self._dn_prefix}nrcellcu{target}", self._written)
        ext: Dict[str, Any] = {"@xmlns": _MOBILITY_NS}
        if "report_configs" in ncell:
            ext["report_config_refs"] = [_scalar_to_text(ref) for ref in _ensure_list(ncell["report_configs"])]
        _write(attrs, "ocudu_nrcellrelation_mobility_extensions", ext, self._written)
        return relation


def _overlay_tracking_area(area, gnbcucp, ext, written):
    """Overlay one cu_cp.amf.supported_tracking_areas entry: tac -> nRTAC, plmn + slices -> RRMPolicyRatio."""
    tac = area.get("tac", 7)  # the gNB's default tracking area (seed_check.OCUDU_DEFAULTS)
    if isinstance(ext, dict):
        _write(ext, "nRTAC", _scalar_to_text(tac), written)
    else:
        logging.warning("Scaffold GNBCUCPFunction has no extension container; dropping the tracking area tac")

    plmns = area.get("plmn_list") or []
    if len(plmns) > 1:
        logging.warning("A tracking area carries %d plmn_list entries; only the first one maps on", len(plmns))
    if not plmns:
        return

    split = _split_plmn(plmns[0].get("plmn"))
    if split is None:
        logging.warning(
            "cu_cp.amf plmn %r is not an unambiguous string; keeping the scaffold's mcc/mnc. "
            'Quote the value (e.g. plmn: "00101") to override it.',
            plmns[0].get("plmn"),
        )
    elif isinstance(gnbcucp.get("attributes", {}).get("pLMNId"), dict):
        _write(gnbcucp["attributes"]["pLMNId"], "mcc", split[0], written)
        _write(gnbcucp["attributes"]["pLMNId"], "mnc", split[1], written)

    # tai_slice_support_list -> one rRMPolicyMemberList entry per slice, which is where the forward path
    # reads sst/sd back from. The members are keyed by mcc/mnc/sd/sst, so each one carries the PLMN too.
    slices = plmns[0].get("tai_slice_support_list") or []
    rrm = gnbcucp.get("RRMPolicyRatio")
    if not slices or not isinstance(rrm, dict):
        return
    rrm_attrs = rrm.setdefault("attributes", {})
    template = _ensure_list(rrm_attrs.get("rRMPolicyMemberList"))
    members = []
    for entry in slices:
        member = copy.deepcopy(template[0]) if template else {}
        if split is not None:
            _write(member, "mcc", split[0], written)
            _write(member, "mnc", split[1], written)
        if "sst" in entry:
            _write(member, "sst", _scalar_to_text(entry["sst"]), written)
        if "sd" in entry:
            _write(member, "sd", _sd_to_hex(entry["sd"]), written)
        members.append(member)
    _write(rrm_attrs, "rRMPolicyMemberList", members, written)
