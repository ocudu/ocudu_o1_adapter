# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""The remote commands that apply a SIB2/3/4 or mobility change to a running gNB without a restart.

Both work on the rendered config, old and new, which is what the gNB runs: a change confined to
cells[].sib.sib2/sib3/sib4 becomes sib_update commands, one confined to cu_cp.mobility.cells and
cu_cp.mobility.report_configs becomes mobility_* commands. LiveUpdateError means the change cannot be
applied this way, and the caller restarts the gNB instead.
"""

from typing import Any, Dict, List

import yaml

import seed_check

LIVE_SIB_TYPES = ("sib2", "sib3", "sib4")


class LiveUpdateError(Exception):
    """The change cannot be applied with remote commands."""


def load_rendered(text: str) -> Dict[str, Any]:
    """A rendered config as the gNB reads it: typed values, but every plmn as the text it is (YAML 1.1 reads
    an unquoted 00101 as a number)."""
    typed = yaml.safe_load(text) or {}
    _restore_text(typed, yaml.load(text, Loader=yaml.BaseLoader) or {})
    return typed


def _restore_text(typed, text, keys=("plmn",)):
    if isinstance(typed, dict) and isinstance(text, dict):
        for key in typed:
            if key in keys and key in text and not isinstance(text[key], (dict, list)):
                typed[key] = text[key]
            elif key in text:
                _restore_text(typed[key], text[key], keys)
    elif isinstance(typed, list) and isinstance(text, list):
        for typed_item, text_item in zip(typed, text):
            _restore_text(typed_item, text_item, keys)


def changed_paths(old: Any, new: Any) -> List[tuple]:
    """The leaf paths whose value differs between two rendered configs (cells inherit cell_cfg)."""
    old_flat = seed_check.flatten(seed_check.effective(old or {}))
    new_flat = seed_check.flatten(seed_check.effective(new or {}))
    return [
        path
        for path in sorted(set(old_flat) | set(new_flat), key=str)
        if path not in old_flat or path not in new_flat or old_flat[path] != new_flat[path]
    ]


def is_live_sib_path(path: tuple) -> bool:
    """A path under cells[].sib.sib2/sib3/sib4."""
    return len(path) >= 4 and path[0] == "cells" and path[2] == "sib" and path[3] in LIVE_SIB_TYPES


def is_live_mobility_path(path: tuple) -> bool:
    """A path under cu_cp.mobility.cells or cu_cp.mobility.report_configs."""
    return len(path) >= 3 and path[:2] == ("cu_cp", "mobility") and path[2] in ("cells", "report_configs")


def is_live_cell_state_path(path: tuple) -> bool:
    """The admin_state or cell_barred of a cu_cp.logical_cells entry. Not its sector_id: the cells a CU-CP is
    started with change only with a restart."""
    return len(path) == 4 and path[:2] == ("cu_cp", "logical_cells") and path[3] in ("admin_state", "cell_barred")


def is_live_path(path: tuple) -> bool:
    """A rendered path the running gNB takes without a restart: SIB2/3/4, mobility, and what the adapter
    applies with commands of its own: the SSB power (ssb_set), slicing (rrm_policy_ratio_set) and a cell's
    admin_state and cell_barred (cell_lock, cell_unlock, cell_bar, cell_unbar)."""
    runtime = len(path) >= 3 and path[0] == "cells" and path[2] in ("ssb", "slicing")
    return runtime or is_live_cell_state_path(path) or is_live_sib_path(path) or is_live_mobility_path(path)


# The values the gNB uses for SIB keys the config file leaves out, in config-file units; sib_update needs
# every one (apps/units/flexible_o_du/o_du_high/du_high/du_high_config.h:895-909, :916, :929-936,
# commands/du_high_remote_commands.cpp:495-536, :564-567, :689-713 @690d1c25).
_SIB2_DEFAULTS = {
    "q_hyst": 3,
    "thresh_serving_low_p": 0,
    "cell_reselection_priority": 6,
    "q_rx_lev_min": -140,
    "s_intra_search_p": 62,
    "t_reselection_nr": 1,
}
_SIB3_NEIGHBOUR_DEFAULTS = {"q_offset_cell": 0}
_SIB4_CARRIER_DEFAULTS = {
    "ssb_scs": 15,
    "derive_ssb_index_from_cell": False,
    "q_rx_lev_min": -140,
    "thresh_x_high_p": 0,
    "thresh_x_low_p": 0,
}


def _half_step(value):
    """A config-file value in dBm or dB as the 2 dB step of the broadcast field, which sib_update takes; the
    gNB divides the same way when it reads the config file
    (apps/units/flexible_o_du/o_du_high/du_high/du_high_config_translators.cpp:222-223, :254-256 @690d1c25)."""
    return int(value) // 2


def sib_content(sib_type: str, sib: Dict[str, Any]) -> Dict[str, Any]:
    """The sib_update content of one rendered SIB2, SIB3 or SIB4 block."""
    if sib_type == "sib2":
        sib2 = dict(_SIB2_DEFAULTS, **sib)
        return {
            "q_hyst_db": sib2["q_hyst"],
            "thresh_serving_low_p": sib2["thresh_serving_low_p"],
            "cell_reselection_priority": sib2["cell_reselection_priority"],
            "q_rx_lev_min": _half_step(sib2["q_rx_lev_min"]),
            "s_intra_search_p": _half_step(sib2["s_intra_search_p"]),
            "t_reselection_nr": sib2["t_reselection_nr"],
        }
    if sib_type == "sib3":
        content: Dict[str, Any] = {}
        if "intra_freq_neigh_cell_list" in sib:
            content["intra_freq_neigh_cell_list"] = [
                dict(_SIB3_NEIGHBOUR_DEFAULTS, **entry) for entry in sib["intra_freq_neigh_cell_list"]
            ]
        if "intra_freq_excluded_cell_list" in sib:
            content["intra_freq_excluded_cell_list"] = [
                {"pci_start": entry["start"], "range": entry["size"]} for entry in sib["intra_freq_excluded_cell_list"]
            ]
        return content
    content = dict(sib)
    if "inter_freq_carrier_freq_list" in sib:
        carriers = []
        for entry in sib["inter_freq_carrier_freq_list"]:
            carrier = dict(_SIB4_CARRIER_DEFAULTS, **entry)
            for key in ("q_rx_lev_min", "thresh_x_high_p", "thresh_x_low_p"):
                carrier[key] = _half_step(carrier[key])
            carriers.append(carrier)
        content["inter_freq_carrier_freq_list"] = carriers
    return content


def sib_update_commands(new: Dict[str, Any], paths: List[tuple]) -> List[Dict[str, Any]]:
    """One sib_update command per cell and changed SIB type: the cell is named by its PLMN and NR cell id
    (gnb_id and sector_id), the content is the whole new SIB."""
    gnb_id = int(new.get("gnb_id", seed_check.OCUDU_DEFAULTS[("gnb_id",)]))
    length = int(new.get("gnb_id_bit_length", seed_check.OCUDU_DEFAULTS[("gnb_id_bit_length",)]))
    cells = seed_check.effective(new).get("cells") or []
    sector_ids = seed_check.sector_ids(cells)
    changed = sorted({(path[1], path[3]) for path in paths if is_live_sib_path(path)})
    commands = []
    for index, sib_type in changed:
        if index >= len(cells):
            raise LiveUpdateError(f"cell {index} is gone")
        cell = cells[index]
        commands.append(
            {
                "cmd": "sib_update",
                "cells": [
                    {
                        "plmn": str(cell.get("plmn", seed_check.OCUDU_DEFAULTS[("cells", "*", "plmn")])),
                        "nci": (gnb_id << (36 - length)) | sector_ids[index],
                        "sib": {
                            "type": sib_type,
                            "content": sib_content(sib_type, (cell.get("sib") or {}).get(sib_type) or {}),
                        },
                    }
                ],
            }
        )
    return commands


# The keys mobility_cell_set and mobility_report_config_set read; an entry with another key cannot be sent
# as it is (apps/units/o_cu_cp/cu_cp/commands/cu_cp_remote_commands.cpp:236-595 @690d1c25).
_LIVE_CELL_KEYS = (
    "nr_cell_id", "gnb_id_bit_length", "pci", "plmn", "tac", "band", "ssb_arfcn", "ssb_scs", "ssb_period",
    "ssb_offset", "ssb_duration", "ncells", "periodic_report_cfg_id",
)  # fmt: skip
_LIVE_REPORT_KEYS = (
    "report_cfg_id", "report_type", "report_interval_ms", "event_triggered_report_type", "meas_trigger_quantity",
    "meas_trigger_quantity_threshold_db", "meas_trigger_quantity_threshold_2_db", "meas_trigger_quantity_offset_db",
    "hysteresis_db", "time_to_trigger_ms", "t312", "periodic_ho_rsrp_offset_db",
)  # fmt: skip


def _entries_by(raw, key) -> Dict[int, Dict[str, Any]]:
    out = {}
    for entry in raw or []:
        if not isinstance(entry, dict) or not isinstance(entry.get(key), int):
            raise LiveUpdateError(f"{key} entry {entry!r} has no integer {key}")
        out[entry[key]] = entry
    return out


def _sendable(entry, key, allowed):
    """An entry about to be sent, refused when it holds a key its command cannot carry (an unchanged entry with
    such a key, a D1 report config say, does not stop the others from going out)."""
    extra = [k for k in entry if k not in allowed]
    if extra:
        raise LiveUpdateError(f"{key} {entry[key]}: {', '.join(extra)} cannot be changed live")
    return entry


def _cell_params(cell):
    if cell is None:
        return None
    params = {k: v for k, v in cell.items() if k not in ("ncells", "periodic_report_cfg_id", "nr_cell_id")}
    params["nci"] = cell["nr_cell_id"]
    return params


def _mobility(doc):
    return ((doc or {}).get("cu_cp") or {}).get("mobility") or {}


def mobility_commands(old: Dict[str, Any], new: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The mobility_* commands that move a running CU-CP from the old to the new cu_cp.mobility, in an order
    it accepts: new report configs and cells of other gNBs first, removals last
    (lib/cu_cp/cell_meas_manager/cell_meas_manager_impl.cpp:299-520 @690d1c25). A cell without
    gnb_id_bit_length is a cell of this CU-CP, which its DU declares over F1: only its relations and periodic
    report are sent."""
    old_mob, new_mob = _mobility(old), _mobility(new)
    old_reports = _entries_by(old_mob.get("report_configs"), "report_cfg_id")
    new_reports = _entries_by(new_mob.get("report_configs"), "report_cfg_id")
    old_cells = _entries_by(old_mob.get("cells"), "nr_cell_id")
    new_cells = _entries_by(new_mob.get("cells"), "nr_cell_id")

    out: Dict[str, List[Dict[str, Any]]] = {name: [] for name in _COMMAND_ORDER}
    for i in sorted(new_reports):
        if old_reports.get(i) != new_reports[i]:
            report = _sendable(new_reports[i], "report_cfg_id", _LIVE_REPORT_KEYS)
            out["mobility_report_config_set"].append(dict(report, cmd="mobility_report_config_set"))
    for i in sorted(old_reports):
        if i not in new_reports:
            out["mobility_report_config_remove"].append({"cmd": "mobility_report_config_remove", "report_cfg_id": i})
    for nci in sorted(set(old_cells) | set(new_cells)):
        _cell_commands(nci, old_cells.get(nci), new_cells.get(nci), out)
    return [command for name in _COMMAND_ORDER for command in out[name]]


_COMMAND_ORDER = (
    "mobility_report_config_set",
    "mobility_cell_set",
    "mobility_periodic_report_set",
    "mobility_neighbor_add",
    "mobility_neighbor_remove",
    "mobility_cell_remove",
    "mobility_report_config_remove",
)


def _cell_commands(nci, old_cell, new_cell, out):
    """Add the commands that move one cu_cp.mobility cell from old_cell to new_cell (either may be None)."""
    old_external = old_cell is not None and "gnb_id_bit_length" in old_cell
    new_external = new_cell is not None and "gnb_id_bit_length" in new_cell
    if old_cell is not None and new_cell is not None and old_external != new_external:
        raise LiveUpdateError(f"cell {nci} changes between another gNB's and this CU-CP's")
    if new_external and _cell_params(old_cell) != _cell_params(new_cell):
        _sendable(new_cell, "nr_cell_id", _LIVE_CELL_KEYS)
        out["mobility_cell_set"].append(dict(_cell_params(new_cell), cmd="mobility_cell_set"))
    if new_cell is None and old_external:
        out["mobility_cell_remove"].append({"cmd": "mobility_cell_remove", "nci": nci})
        return  # mobility_cell_remove drops its relations
    old_periodic = (old_cell or {}).get("periodic_report_cfg_id")
    new_periodic = (new_cell or {}).get("periodic_report_cfg_id")
    if old_periodic != new_periodic:
        command: Dict[str, Any] = {"cmd": "mobility_periodic_report_set", "nci": nci}
        if new_periodic is not None:
            command["report_cfg_id"] = new_periodic
        out["mobility_periodic_report_set"].append(command)
    old_neighbours = _entries_by((old_cell or {}).get("ncells"), "nr_cell_id")
    new_neighbours = _entries_by((new_cell or {}).get("ncells"), "nr_cell_id")
    for neighbour in sorted(new_neighbours):
        if old_neighbours.get(neighbour) != new_neighbours[neighbour]:
            out["mobility_neighbor_add"].append(
                {
                    "cmd": "mobility_neighbor_add",
                    "nci": nci,
                    "neighbor_nci": neighbour,
                    "report_configs": new_neighbours[neighbour].get("report_configs"),
                }
            )
    for neighbour in sorted(old_neighbours):
        if neighbour not in new_neighbours:
            out["mobility_neighbor_remove"].append(
                {"cmd": "mobility_neighbor_remove", "nci": nci, "neighbor_nci": neighbour}
            )
