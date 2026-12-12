# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""The cu_cp part of yaml_to_netconf: the GNBCUCPFunction endpoints, tracking area, extension leaves and
the cells (the NRCellCU objects of cu_cp.mobility and cu_cp.logical_cells, and their NRCellRelations)."""

import copy
import logging
from typing import Any, Dict, List, Tuple

import seed_check
from seed_xml import _ensure_list, _merge, _overlay_endpoint, _scalar_to_text, _sd_to_hex, _split_plmn, _write

_CUCP_NS = "urn:ocudu-gnbcucpfunction-extension:1.0"

# cu_cp.e1ap / cu_cp.f1ap keys of the EP_E1 / EP_F1C extension, and the cu_cp.xnap timers
# (gnbcucpfunction-extensions.yang).
_ENDPOINT_KNOBS = ("procedure_timeout",)
_XNAP_TIMERS = ("procedure_timeout", "reconnect_timer", "no_connection_init")

# cu_cp.amf keys that land on EP_NgC itself; the rest of the block mirrors its OCUDU extension.
_AMF_ENDPOINT_KEYS = ("addrs", "bind_addrs", "supported_tracking_areas")


def overlay_cucp(cu_cp, gnbcucp, written, gnb_id=(411, 22), managed_element_id=""):
    """Overlay the cu_cp block of a srsRAN YAML config onto a scaffold GNBCUCPFunction element, in place.

    gnb_id is the (gNBId, gNBIdLength) of the seed, which the cells need to tell a cell's local id from
    its NR cell id; managed_element_id goes into the DNs mobility writes.
    """
    ext = gnbcucp.get("ocudu_gnbcucpfunction_extensions")
    if cu_cp.get("amf") is not None:
        _overlay_amf(cu_cp["amf"] or {}, gnbcucp, ext, written)

    _overlay_cucp_endpoints(cu_cp, gnbcucp, written)

    # cu_cp.xnap: the timers; the Xn gateways (addresses) are not in the model and stay in the residual.
    xnap = {key: value for key, value in (cu_cp.get("xnap") or {}).items() if key in _XNAP_TIMERS}
    if xnap and isinstance(ext, dict):
        _merge(ext, "xnap", xnap, written)

    # The flat cu_cp scalars and the rrc and security blocks mirror the GNBCUCPFunction extension
    # one-for-one (netconf_to_yaml.extract_cucp_config forwards them by shape).
    mirrored = {key: value for key, value in cu_cp.items() if key in ("rrc", "security") or _is_scalar(value)}
    if mirrored:
        if isinstance(ext, dict):
            for key, value in mirrored.items():
                _merge(ext, key, value, written)
        else:
            logging.warning("Scaffold GNBCUCPFunction has no extension container; dropping %s", ", ".join(mirrored))

    if cu_cp.get("mobility") or cu_cp.get("logical_cells"):
        _overlay_cells(cu_cp, gnbcucp, written, gnb_id, managed_element_id)


def _overlay_cucp_endpoints(cu_cp, gnbcucp, written):
    """Overlay cu_cp.e1ap / cu_cp.f1ap: the bind address onto EP_E1 / EP_F1C (the CU-CP terminates E1 and
    F1-C as a server, so it only binds) and the rest onto the endpoint's OCUDU extension."""
    for section, ep_key, ext_key in (
        ("e1ap", "EP_E1", "ocudu_ep_e1_extensions"),
        ("f1ap", "EP_F1C", "ocudu_ep_f1c_extensions"),
    ):
        block = cu_cp.get(section) or {}
        if not block:
            continue
        attrs = _overlay_endpoint(gnbcucp, ep_key, written, block.get("bind_addrs"))
        knobs = {key: value for key, value in block.items() if key in _ENDPOINT_KNOBS}
        if knobs and attrs is not None:
            attrs.setdefault(ext_key, {"@xmlns": _CUCP_NS})
            _merge(attrs, ext_key, knobs, written)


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


def _served_plmn(cu_cp):
    """The (mcc, mnc) of the first PLMN the CU-CP serves, which is the PLMN the CU-CP addresses its own
    cells with (the cgi of cell_lock, cell_bar and cell_status): OCUDU's default without a tracking area,
    None for a value that cannot be split (the scaffold's PLMN is kept then, as on the GNBCUCPFunction)."""
    areas = (cu_cp.get("amf") or {}).get("supported_tracking_areas") or []
    if not areas:
        return "001", "01"
    try:
        return _split_plmn(areas[0]["plmn_list"][0]["plmn"])
    except (KeyError, IndexError, TypeError):
        return None


def _overlay_cells(cu_cp, gnbcucp, written, gnb_id, managed_element_id):
    """Overlay the cells of this CU-CP.

    cu_cp.mobility: the flags and report configs onto the mobility extension, every cell of this gNB onto
    an NRCellCU (cellLocalId from its NR cell id) with its periodic report config, and every neighbour of
    such a cell onto an NRCellRelation that names the neighbour's NRCellCU.

    cu_cp.logical_cells: every entry onto the NRCellCU whose cellLocalId is its sector_id, with its
    admin_state and cell_barred (OCUDU's defaults for a key the entry leaves out), so a cell that
    cu_cp.mobility names as well is one NRCellCU.

    Inverse of netconf_to_yaml.extract_cucp_mobility_config and extract_logical_cells. A cell of another
    gNB has no NRCellCU here and is left out (the round-trip check reports it).
    """
    mobility = cu_cp.get("mobility") or {}
    if mobility:
        mob_ext = gnbcucp.setdefault("ocudu_gnbcucpfunction_mobility_extensions", {"@xmlns": _MOBILITY_NS})
        for key in _MOBILITY_FLAGS:
            if key in mobility:
                _write(mob_ext, key, _scalar_to_text(mobility[key]), written)
        if mobility.get("report_configs"):
            _merge(mob_ext, "report_configs", mobility["report_configs"], written)

    templates = _ensure_list(gnbcucp.get("NRCellCU"))
    if not templates:
        logging.warning("Scaffold GNBCUCPFunction has no NRCellCU; dropping the cu_cp.mobility and logical_cells cells")
        return
    cells = _CucpCells(gnbcucp, templates[0], gnb_id, managed_element_id, written, _served_plmn(cu_cp))
    _write(gnbcucp, "NRCellCU", cells.build(mobility.get("cells") or [], cu_cp.get("logical_cells") or []), written)
    if cells.network:
        _write(gnbcucp, "NRNetwork", cells.network, written)


_NRNETWORK_ID = "nrnet1"
# OCUDU extension leaves of an ExternalNRCellCU (gnbcucpfunction-mobility-extensions.yang).
_EXTERNAL_CELL_EXTENSION_KEYS = ("band", "tac", "ssb_period", "ssb_offset", "ssb_duration")
# Keys of a cell of another gNB that the 3GPP objects carry.
_EXTERNAL_CELL_3GPP_KEYS = ("nr_cell_id", "gnb_id_bit_length", "pci", "plmn", "ssb_arfcn", "ssb_scs")


class _CucpCells:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """Builds the NRCellCU objects of this gNB's cells: those of cu_cp.mobility with their NRCellRelations
    and those of cu_cp.logical_cells with their state. Also the NRNetwork that holds the mobility cells of
    other gNBs: an ExternalGNBCUCPFunction per gNB with its ExternalNRCellCUs, and an NRFrequency per SSB
    carrier they use."""

    def __init__(
        self, gnbcucp, template, gnb_id, managed_element_id, written, plmn=None
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self._gnb, self._length = gnb_id
        self._written = written
        self._template = copy.deepcopy(template)
        self._template.pop("NRCellRelation", None)
        attrs = self._template.setdefault("attributes", {})
        attrs.pop("ocudu_nrcellcu_mobility_extensions", None)
        attrs.pop("ocudu_nrcellcu_extensions", None)
        # The scaffold's cell serves the scaffold's PLMN: a cell of this CU-CP serves the CU-CP's.
        plmn_info = next(iter(_ensure_list(attrs.get("pLMNInfoList"))), None)
        if plmn is not None and isinstance(plmn_info, dict):
            attrs["pLMNInfoList"] = dict(plmn_info, mcc=plmn[0], mnc=plmn[1])
        self._relation_template = next(iter(_ensure_list(template.get("NRCellRelation"))), None)
        self._cucp_dn = f"ManagedElement={managed_element_id},GNBCUCPFunction={gnbcucp.get('id')}"
        self._dns: Dict[int, str] = {}  # NR cell id -> DN of its NRCellCU or ExternalNRCellCU
        self._local_ids: Dict[int, int] = {}
        self._external_gnbs: Dict[Tuple[int, int], Dict[str, Any]] = {}
        self._frequencies: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.network: List[Dict[str, Any]] = []

    def build(self, mobility_cells, logical_cells=()):
        """The NRCellCU list of the given cu_cp.mobility.cells and cu_cp.logical_cells entries, the mobility
        cells first; fills network with the mobility cells of other gNBs."""
        logical = {}
        for entry in logical_cells:
            try:
                logical[int(str((entry or {})["sector_id"]), 0)] = entry
            except (KeyError, ValueError):
                logging.warning("cu_cp.logical_cells entry %r has no sector_id; left out", entry)
        own = []
        for cell in mobility_cells:
            nci = int(str(cell.get("nr_cell_id")), 0)
            shift = 36 - self._length
            if nci >> shift == self._gnb and not any(key in cell for key in _EXTERNAL_CELL_EXTENSION_KEYS + ("pci",)):
                self._local_ids[nci] = nci & ((1 << shift) - 1)
                self._dns[nci] = f"{self._cucp_dn},NRCellCU=nrcellcu{self._local_ids[nci]}"
                own.append((cell, self._local_ids[nci]))
            else:
                self._external_cell(cell, nci)
        if self._external_gnbs:
            network: Dict[str, Any] = {"@xmlns": "urn:3gpp:sa5:_3gpp-nr-nrm-nrnetwork", "id": _NRNETWORK_ID}
            if self._frequencies:
                network["NRFrequency"] = list(self._frequencies.values())
            network["ExternalGNBCUCPFunction"] = list(self._external_gnbs.values())
            self.network = [network]
        nodes = [self._cell(cell, local_id, logical.pop(local_id, None)) for cell, local_id in own]
        return nodes + [self._cell({}, local_id, entry) for local_id, entry in logical.items()]

    def _external_cell(self, cell, nci):
        """An ExternalNRCellCU (under its gNB's ExternalGNBCUCPFunction) for a cell of another gNB."""
        missing = [key for key in ("pci", "plmn", "ssb_arfcn", "ssb_scs") if key not in cell]
        if missing:
            logging.warning(
                "cu_cp.mobility cell %s of another gNB lacks %s; left out", cell.get("nr_cell_id"), ", ".join(missing)
            )
            return
        length = int(cell.get("gnb_id_bit_length", self._length))
        gnb, local_id = nci >> (36 - length), nci & ((1 << (36 - length)) - 1)
        mcc, mnc = _split_plmn(str(cell["plmn"])) or ("001", "01")
        network_dn = f"{self._cucp_dn},NRNetwork={_NRNETWORK_ID}"

        frequency_id = self._frequency_id(cell)

        ext_gnb = self._external_gnbs.setdefault(
            (gnb, length),
            {
                "@xmlns": "urn:3gpp:sa5:_3gpp-nr-nrm-externalgnbcucpfunction",
                "id": f"gnb{gnb}-{length}",
                "attributes": {"gNBId": str(gnb), "gNBIdLength": str(length), "pLMNId": {"mcc": mcc, "mnc": mnc}},
                "ExternalNRCellCU": [],
            },
        )
        attrs: Dict[str, Any] = {
            "cellLocalId": str(local_id),
            "nRPCI": _scalar_to_text(cell["pci"]),
            "pLMNIdList": {"mcc": mcc, "mnc": mnc},
            "nRFrequencyRef": f"{network_dn},NRFrequency={frequency_id}",
        }
        ext = {key: _scalar_to_text(cell[key]) for key in _EXTERNAL_CELL_EXTENSION_KEYS if key in cell}
        if ext:
            attrs["ocudu_externalnrcellcu_mobility_extensions"] = dict({"@xmlns": _MOBILITY_NS}, **ext)
        ext_gnb["ExternalNRCellCU"].append({"id": f"cell{local_id}", "attributes": attrs})
        self._dns[nci] = f"{network_dn},ExternalGNBCUCPFunction={ext_gnb['id']},ExternalNRCellCU=cell{local_id}"
        for key in cell:
            if key not in _EXTERNAL_CELL_3GPP_KEYS + _EXTERNAL_CELL_EXTENSION_KEYS:
                logging.warning("cu_cp.mobility cell %s: no model for %s", cell.get("nr_cell_id"), key)

    def _frequency_id(self, cell):
        """The id of the NRFrequency of a cell's SSB carrier, added on first use."""
        freq_key = (_scalar_to_text(cell["ssb_arfcn"]), _scalar_to_text(cell["ssb_scs"]))
        if freq_key not in self._frequencies:
            self._frequencies[freq_key] = {
                "@xmlns": "urn:3gpp:sa5:_3gpp-nr-nrm-nrfrequency",
                "id": f"nrfreq{len(self._frequencies) + 1}",
                "attributes": {"absoluteFrequencySSB": freq_key[0], "ssbSubCarrierSpacing": freq_key[1]},
            }
        return self._frequencies[freq_key]["id"]

    def _cell(self, cell, local_id, logical=None):
        node = copy.deepcopy(self._template)
        node["id"] = f"nrcellcu{local_id}"
        attrs = node.setdefault("attributes", {})
        _write(attrs, "cellLocalId", str(local_id), self._written)
        if logical is not None:
            # Both leaves, also at OCUDU's default: the extension on any NRCellCU is what makes the
            # adapter render cu_cp.logical_cells, as the YAML has it.
            state = {
                "@xmlns": _CUCP_NS,
                "admin_state": _scalar_to_text(logical.get("admin_state", "unlocked")).lower(),
                "cell_barred": _scalar_to_text(logical.get("cell_barred", False)).lower(),
            }
            _write(attrs, "ocudu_nrcellcu_extensions", state, self._written)
        if "periodic_report_cfg_id" in cell:
            ext = {"@xmlns": _MOBILITY_NS, "periodic_report_cfg_id": _scalar_to_text(cell["periodic_report_cfg_id"])}
            _write(attrs, "ocudu_nrcellcu_mobility_extensions", ext, self._written)
        relations = [self._relation(local_id, index, ncell) for index, ncell in enumerate(cell.get("ncells") or [])]
        if any(relations):
            node["NRCellRelation"] = [relation for relation in relations if relation]
        return node

    def _relation(self, local_id, index, ncell):
        target_dn = self._dns.get(int(str(ncell.get("nr_cell_id")), 0))
        if target_dn is None:
            logging.warning(
                "cu_cp.mobility neighbour %s is no cu_cp.mobility cell; no NRCellRelation", ncell.get("nr_cell_id")
            )
            return None
        relation = copy.deepcopy(self._relation_template) if self._relation_template else {}
        relation["id"] = f"rel-{local_id}-{index}"
        attrs = relation.setdefault("attributes", {})
        _write(attrs, "adjacentNRCellRef", target_dn, self._written)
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
