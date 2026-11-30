# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""The cu_cp.mobility part of netconf_to_yaml: report configs, the cells of this CU-CP (NRCellCU) and of other
gNBs (ExternalNRCellCU) and the neighbour relations between them."""

import logging
from typing import Any, Dict, List

from xml_utils import coerce_xml_value, ensure_list, timestamp_to_unix_ms


def _report_configs(mob_ext):
    """The cu_cp.mobility.report_configs entries of the mobility extension."""
    report_configs: List[Dict[str, Any]] = []
    if not mob_ext:
        return report_configs
    for rc in ensure_list(mob_ext.get("report_configs")):
        entry = {}
        for key in (
            "report_cfg_id",
            "report_type",
            "periodic_ho_rsrp_offset_db",
            "event_triggered_report_type",
            "meas_trigger_quantity",
            "meas_trigger_quantity_threshold_db",
            "meas_trigger_quantity_threshold_2_db",
            "meas_trigger_quantity_offset_db",
            "hysteresis_db",
            "time_to_trigger_ms",
            "t312",
            "distance_thresh_from_ref1_km",
            "distance_thresh_from_ref2_km",
            "hysteresis_location_km",
            "ref_location1",
            "ref_location2",
            "t1_thres",
            "duration_s",
            "report_interval_ms",
        ):
            if key in rc:
                value = rc[key]
                if key == "t1_thres":
                    value = timestamp_to_unix_ms(value)
                else:
                    value = coerce_xml_value(value)
                entry[key] = value
        if entry:
            report_configs.append(entry)
    return report_configs


def extract_cucp_mobility_config(raw_config):
    """Extract cu_cp.mobility from the NETCONF tree.

    Returns a dict mirroring the gNB YAML mobility block, or None if no
    mobility extension data is present.
    """
    try:
        nc_cucp = raw_config["data"]["ManagedElement"]["GNBCUCPFunction"]
    except KeyError:
        return None

    mob_ext = nc_cucp.get("ocudu_gnbcucpfunction_mobility_extensions") or {}
    external_cells, nci_by_external_id = _external_mobility_cells(nc_cucp)
    mobility_cells = _own_mobility_cells(nc_cucp, nci_by_external_id) + external_cells
    report_configs = _report_configs(mob_ext)

    mobility: Dict[str, Any] = {}
    for key in ("trigger_handover_from_measurements", "trigger_cho_on_ue_setup"):
        if key in mob_ext:
            mobility[key] = str(mob_ext[key]).lower()
    if "cho_timeout_ms" in mob_ext:
        mobility["cho_timeout_ms"] = int(mob_ext["cho_timeout_ms"])
    if mobility_cells:
        mobility["cells"] = mobility_cells
    if report_configs:
        mobility["report_configs"] = report_configs

    return mobility or None


def _own_mobility_cells(nc_cucp, nci_by_external_id):
    """The cu_cp.mobility cells of this CU-CP: every NRCellCU with a periodic report config or neighbours."""
    # NCI = (gNBId << (36 - gNBIdLength)) | cellLocalId per 3GPP TS 38.300.
    cucp_attrs = nc_cucp["attributes"]
    shift = 36 - int(cucp_attrs["gNBIdLength"])
    nrcellcu_list = ensure_list(nc_cucp.get("NRCellCU"))
    nci_by_id = {
        str(cell["id"]): (int(cucp_attrs["gNBId"]) << shift) | int(cell["attributes"]["cellLocalId"])
        for cell in nrcellcu_list
    }

    cells = []
    for nrcellcu in nrcellcu_list:
        cellcu_mob = nrcellcu.get("attributes", {}).get("ocudu_nrcellcu_mobility_extensions") or {}
        cell_entry: Dict[str, Any] = {"nr_cell_id": f"0x{nci_by_id[str(nrcellcu['id'])]:x}"}
        if "periodic_report_cfg_id" in cellcu_mob:
            cell_entry["periodic_report_cfg_id"] = int(cellcu_mob["periodic_report_cfg_id"])
        relations = ensure_list(nrcellcu.get("NRCellRelation"))
        ncells = [ncell for ncell in (_neighbour(rel, nci_by_id, nci_by_external_id) for rel in relations) if ncell]
        if ncells:
            cell_entry["ncells"] = ncells
        if "periodic_report_cfg_id" in cell_entry or "ncells" in cell_entry:
            cells.append(cell_entry)
    return cells


def _neighbour(relation, nci_by_id, nci_by_external_id):
    """The cu_cp.mobility.cells[].ncells entry of an NRCellRelation, or None when its target is unknown."""
    attrs = relation.get("attributes", {})
    target_nci = _relation_target(attrs.get("adjacentNRCellRef") or "", nci_by_id, nci_by_external_id)
    if target_nci is None:
        return None
    ncell: Dict[str, Any] = {"nr_cell_id": f"0x{target_nci:x}"}
    refs = attrs.get("ocudu_nrcellrelation_mobility_extensions", {}).get("report_config_refs")
    if refs is not None:
        ncell["report_configs"] = [int(r) for r in ensure_list(refs)]
    return ncell


def _dn_components(dn):
    """A DN's RDNs as (class, id) pairs, e.g. 'ManagedElement=me1,GNBCUCPFunction=cucp1'."""
    return [tuple(part.strip() for part in rdn.split("=", 1)) for rdn in str(dn).split(",") if "=" in rdn]


def _relation_target(dn, nci_by_id, nci_by_external_id):
    """The NR cell id an NRCellRelation's adjacentNRCellRef names: an NRCellCU of this CU-CP, or an
    ExternalNRCellCU of an ExternalGNBCUCPFunction."""
    rdns = dict(_dn_components(dn))
    if "ExternalNRCellCU" in rdns:
        return nci_by_external_id.get((rdns.get("ExternalGNBCUCPFunction", ""), rdns["ExternalNRCellCU"]))
    return nci_by_id.get(rdns.get("NRCellCU"))


# OCUDU extension leaf -> cu_cp.mobility.cells[] key of a cell of another gNB.
_EXTERNAL_CELL_EXTENSION_KEYS = ("band", "tac", "ssb_period", "ssb_offset", "ssb_duration")


def _external_cell(attrs, gnb_id, length, frequencies):
    """The cu_cp.mobility.cells entry of an ExternalNRCellCU of the gNB (gnb_id, length)."""
    nci = (gnb_id << (36 - length)) | int(attrs["cellLocalId"])
    plmn = ensure_list(attrs.get("pLMNIdList"))[0]
    freq_id = dict(_dn_components(attrs.get("nRFrequencyRef", ""))).get("NRFrequency", "")
    if freq_id not in frequencies:
        raise ValueError(f"its nRFrequencyRef names no NRFrequency of the NRNetwork: {freq_id!r}")
    freq = frequencies[freq_id]
    cell = {
        "nr_cell_id": f"0x{nci:x}",
        "gnb_id_bit_length": length,
        "pci": int(attrs["nRPCI"]),
        "plmn": plmn["mcc"] + plmn["mnc"],
        "ssb_arfcn": int(freq["absoluteFrequencySSB"]),
        "ssb_scs": int(freq["ssbSubCarrierSpacing"]),
    }
    ext = attrs.get("ocudu_externalnrcellcu_mobility_extensions") or {}
    cell.update({key: coerce_xml_value(ext[key]) for key in _EXTERNAL_CELL_EXTENSION_KEYS if key in ext})
    return cell


def _external_mobility_cells(nc_cucp):
    """The cu_cp.mobility cells of other gNBs: every ExternalNRCellCU of the CU-CP's NRNetworks, with its
    NRFrequency's SSB ARFCN and spacing. Returns the cells and their NR cell ids by
    (ExternalGNBCUCPFunction id, ExternalNRCellCU id)."""
    cells: List[Dict[str, Any]] = []
    nci_by_external_id = {}
    for network in ensure_list(nc_cucp.get("NRNetwork")):
        frequencies = {
            str(freq.get("id")): freq.get("attributes") or {} for freq in ensure_list(network.get("NRFrequency"))
        }
        for ext_gnb in ensure_list(network.get("ExternalGNBCUCPFunction")):
            gnb_attrs = ext_gnb.get("attributes") or {}
            gnb_id, length = int(gnb_attrs["gNBId"]), int(gnb_attrs["gNBIdLength"])
            for ext_cell in ensure_list(ext_gnb.get("ExternalNRCellCU")):
                try:
                    cell = _external_cell(ext_cell.get("attributes") or {}, gnb_id, length, frequencies)
                except (KeyError, IndexError, TypeError, ValueError) as e:
                    # One bad cell must not drop the whole cu_cp.mobility block; relations to it are skipped.
                    logging.warning(
                        "Skipping ExternalNRCellCU %s of ExternalGNBCUCPFunction %s: %s",
                        ext_cell.get("id"),
                        ext_gnb.get("id"),
                        e,
                    )
                    continue
                nci_by_external_id[(str(ext_gnb.get("id")), str(ext_cell.get("id")))] = int(cell["nr_cell_id"], 16)
                cells.append(cell)
    return cells, nci_by_external_id
