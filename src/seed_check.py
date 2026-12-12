# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Check a seed built by yaml_to_netconf against the YAML it came from.

The seed is rendered back with the adapter's own forward path (the templates the live adapter writes
the gNB config with) and the result is compared with the input the way OCUDU reads a config:

  - every scalar as text (YAML 1.1 octal and bool guessing aside), case-insensitive, numbers by value,
    so 0x200000 and 2097152 are the same cell id
  - a one-element list and its only element are the same value (OCUDU takes either for a list option)
  - an empty map, an empty list and an empty value are no value
  - each cells entry starts from cell_cfg, and a config with no cells list has the one cell cell_cfg
    describes

A key the round trip does not reproduce has no home in the model: it goes into the residual, a partial
config of the same shape that has to reach OCUDU some other way. A value the round trip changes, and a
key it adds that is not OCUDU's own default, are errors: the seed would run a different config than
the YAML describes.
"""

import fnmatch
from typing import Any, Dict, List, Tuple

import yaml

Path = Tuple[Any, ...]

# Keys the forward path renders whether or not the YAML has them, with the value OCUDU uses when the key
# is absent (OCUDU @690d1c25). yaml_to_netconf writes these defaults into the seed for a YAML without the
# key, so an added key that carries its default changes nothing. '*' matches any list index.
OCUDU_DEFAULTS: Dict[Path, str] = {
    # apps/units/o_cu_cp/cu_cp/cu_cp_unit_config.h:519, cu_up_unit_config.h:122, du_high_config.h:1750
    ("gnb_id",): "411",
    ("gnb_id_bit_length",): "22",
    # apps/units/o_cu_cp/cu_cp/cu_cp_unit_config.h:517
    ("ran_node_name",): "ocucp01",
    # apps/units/o_cu_up/cu_up/cu_up_unit_config.h:124 (gnb_cu_up_id_t::min)
    ("gnb_cu_up_id",): "0",
    # apps/units/flexible_o_du/o_du_high/du_high/du_high_config.h:1752 (gnb_du_id_t::min)
    ("gnb_du_id",): "0",
    # apps/units/flexible_o_du/o_du_high/du_high/du_high_config.h:1429
    ("cells", "*", "enabled"): "true",
    # apps/units/flexible_o_du/o_du_high/du_high/du_high_config.h:1396, :1400, :1406, :1419, :1423
    ("cells", "*", "pci"): "1",
    ("cells", "*", "dl_arfcn"): "536020",
    ("cells", "*", "channel_bandwidth_MHz"): "20",
    ("cells", "*", "plmn"): "00101",
    ("cells", "*", "tac"): "7",
    # apps/units/o_cu_cp/cu_cp/cu_cp_unit_config.h:57, :59, :64 and :41 (sd)
    ("cu_cp", "amf", "addrs"): "127.0.1.100",
    ("cu_cp", "amf", "bind_addrs"): "127.0.0.1",
    ("cu_cp", "amf", "supported_tracking_areas", "0", "tac"): "7",
    ("cu_cp", "amf", "supported_tracking_areas", "0", "plmn_list", "0", "plmn"): "00101",
    ("cu_cp", "amf", "supported_tracking_areas", "0", "plmn_list", "0", "tai_slice_support_list", "0", "sst"): "1",
    # apps/units/o_cu_cp/cu_cp/cu_cp_unit_config.h:212, :215
    ("cu_cp", "logical_cells", "*", "admin_state"): "unlocked",
    ("cu_cp", "logical_cells", "*", "cell_barred"): "false",
    # apps/units/flexible_o_du/o_du_high/du_high/du_high_config.h:1349, :1352
    ("cells", "*", "slicing", "*", "sched_cfg", "min_prb_policy_ratio"): "0",
    ("cells", "*", "slicing", "*", "sched_cfg", "max_prb_policy_ratio"): "100",
    (
        "cu_cp",
        "amf",
        "supported_tracking_areas",
        "*",
        "plmn_list",
        "*",
        "tai_slice_support_list",
        "*",
        "sd",
    ): "16777215",
}


# The ru_ofh options a top-level ru_ofh block hands down to each of its cells, a cell's own value winning
# (apps/units/flexible_o_du/split_7_2/helpers/ru_ofh_config_cli11_schema.cpp:45-350, applied at :395 @690d1c25).
RU_OFH_BASE_CELL_KEYS = frozenset(
    {
        "ru_bandwidth_MHz", "t1a_max_cp_dl", "t1a_min_cp_dl", "t1a_max_cp_ul", "t1a_min_cp_ul", "t1a_max_up",
        "t1a_min_up", "ta4_max", "ta4_min", "is_prach_cp_enabled", "ignore_ecpri_seq_id", "ignore_ecpri_payload_size",
        "ignore_prach_start_symbol", "log_lates_as_warnings", "warn_unreceived_ru_frames", "compr_method_ul",
        "compr_bitwidth_ul", "compr_method_dl", "compr_bitwidth_dl", "compr_method_prach", "compr_bitwidth_prach",
        "enable_ul_static_compr_hdr", "enable_dl_static_compr_hdr", "fs_offset_dl", "fs_offset_ul",
        "ru_reference_level_dBFS", "subcarrier_rms_backoff_dB", "iq_scaling", "cplane_prach_fft_len",
    }
)  # fmt: skip


def ru_ofh_cells(ru_ofh):
    """The ru_ofh cells as the gNB reads them: each one starts from the top-level base-cell options."""
    base = {key: value for key, value in (ru_ofh or {}).items() if key in RU_OFH_BASE_CELL_KEYS}
    return [_merge_cell(base, cell or {}) for cell in (ru_ofh or {}).get("cells") or []]


def _merge_cell(base, over):
    """A cell's config on top of cell_cfg: maps merge key by key, anything else replaces."""
    if isinstance(base, dict) and isinstance(over, dict):
        merged = dict(base)
        for key, value in over.items():
            merged[key] = _merge_cell(base[key], value) if key in base else value
        return merged
    return over


def effective(cfg):
    """The config as OCUDU applies it: every cells entry starts from cell_cfg."""
    cfg = dict(cfg or {})
    if "cell_cfg" in cfg or "cells" in cfg:
        base = cfg.pop("cell_cfg", None) or {}
        cfg["cells"] = [_merge_cell(base, cell or {}) for cell in (cfg.get("cells") or [{}])]
    if isinstance(cfg.get("ru_ofh"), dict) and cfg["ru_ofh"].get("cells"):
        rest = {key: value for key, value in cfg["ru_ofh"].items() if key not in RU_OFH_BASE_CELL_KEYS}
        cfg["ru_ofh"] = dict(rest, cells=ru_ofh_cells(cfg["ru_ofh"]))
    return cfg


def _mobility_cells(cfg):
    return (((cfg or {}).get("cu_cp") or {}).get("mobility") or {}).get("cells")


def align_mobility_cells(cfg, rendered):
    """cfg's cu_cp.mobility.cells in the order rendered lists them, cells it does not list last.

    OCUDU keys these cells by nr_cell_id and ignores their order
    (apps/units/o_cu_cp/cu_cp/cu_cp_config_translators.cpp:600 @690d1c25), while the render puts the
    gNB's own cells first. The rendered order keeps the residual's list indices valid for a merge into
    the rendered config."""
    cells, order = _mobility_cells(cfg), _mobility_cells(rendered)
    if not isinstance(cells, list) or not isinstance(order, list):
        return
    rank: Dict[Any, int] = {}
    for index, cell in enumerate(order):
        rank.setdefault(normalize((cell or {}).get("nr_cell_id")), index)
    cells.sort(key=lambda cell: rank.get(normalize((cell or {}).get("nr_cell_id")), len(order)))


def _logical_cells(cfg):
    return ((cfg or {}).get("cu_cp") or {}).get("logical_cells")


def align_logical_cells(cfg, rendered):
    """cfg's cu_cp.logical_cells in the order rendered lists them, cells it does not list last.

    OCUDU keys these cells by sector_id and ignores their order (lib/cu_cp/logical_cell_manager.cpp:14
    @690d1c25), while the render orders them by sector_id."""
    cells, order = _logical_cells(cfg), _logical_cells(rendered)
    if not isinstance(cells, list) or not isinstance(order, list):
        return
    rank: Dict[Any, int] = {}
    for index, cell in enumerate(order):
        rank.setdefault(normalize((cell or {}).get("sector_id")), index)
    cells.sort(key=lambda cell: rank.get(normalize((cell or {}).get("sector_id")), len(order)))


def _is_empty(value):
    return value is None or value == "" or (isinstance(value, (dict, list)) and not value)


def flatten(node, path: Path = ()) -> Dict[Path, Any]:
    """Leaf path -> value. Empty values are dropped and a one-element scalar list is its element."""
    out: Dict[Path, Any] = {}
    if isinstance(node, list) and len(node) == 1 and not isinstance(node[0], (dict, list)):
        node = node[0]
    if isinstance(node, dict):
        for key, value in node.items():
            out.update(flatten(value, path + (str(key),)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            out.update(flatten(value, path + (index,)))
    elif not _is_empty(node):
        out[path] = node
    return out


def normalize(value):
    """A scalar as OCUDU compares it: case-insensitive text, numbers (decimal or 0x hex) by value."""
    text = str(value).strip().lower()
    try:
        return int(text, 0) if text.startswith(("0x", "-0x")) else float(text)
    except ValueError:
        return text


def show(path: Path) -> str:
    """A path as a YAML key path, e.g. cells[0].sib.si_window_length."""
    out = ""
    for part in path:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else part)
    return out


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


def default_ngu_bind(cfg) -> str:
    """The NG-U bind address the gNB uses when cu_up.ngu lists no socket: the first AMF bind address of the
    gNB or CU (apps/gnb/gnb.cpp:192, apps/cu/cu.cpp:176), the socket default 127.0.0.1 in a CU-UP alone
    (apps/cu_up/cu_up.cpp:162, cu_up_unit_config.h:43 @690d1c25)."""
    amf = ((cfg or {}).get("cu_cp") or {}).get("amf") or {}
    binds = amf.get("bind_addrs", OCUDU_DEFAULTS[("cu_cp", "amf", "bind_addrs")])
    return str(binds[0] if isinstance(binds, list) and binds else binds)


def default_cuup_plmns(cfg) -> list:
    """The cu_up.plmn_list the gNB uses when the config has none: the distinct PLMNs of the CU-CP's supported
    tracking areas in a gNB or CU (apps/gnb/gnb.cpp:198, apps/cu/cu.cpp:187), which default to 00101 like the
    CU-UP alone (apps/cu_up/cu_up.cpp:157 @690d1c25)."""
    amf = ((cfg or {}).get("cu_cp") or {}).get("amf") or {}
    plmns = []
    for area in amf.get("supported_tracking_areas") or [{"plmn_list": [{"plmn": "00101"}]}]:
        for item in area.get("plmn_list") or []:
            if str(item.get("plmn")) not in plmns:
                plmns.append(str(item.get("plmn")))
    return plmns or ["00101"]


def _default_for(path: Path, given: dict):
    if path[:2] == ("cu_up", "plmn_list") and len(path) <= 3:
        plmns = default_cuup_plmns(given)
        index = path[2] if len(path) == 3 else 0
        return plmns[index] if isinstance(index, int) and index < len(plmns) else None
    if path == ("cu_up", "ngu", "socket", 0, "bind_addr"):
        return default_ngu_bind(given)
    if len(path) == 3 and path[0] == "cells" and path[2] == "sector_id":
        cells = given.get("cells") or []
        return str(sector_ids(cells)[path[1]]) if path[1] < len(cells) else None
    text = tuple(str(part) for part in path)
    for pattern, value in OCUDU_DEFAULTS.items():
        if len(pattern) == len(text) and all(fnmatch.fnmatchcase(p, q) for p, q in zip(text, pattern)):
            return value
    return None


def _first_missing(path: Path, back: Any):
    """Index of the first component of path that back does not have (None when it has them all)."""
    node = back
    for depth, part in enumerate(path):
        if isinstance(node, list) and len(node) == 1 and not isinstance(node[0], (dict, list)):
            node = node[0]
        if isinstance(part, int):
            if not isinstance(node, list) or part >= len(node):
                return depth
        elif not isinstance(node, dict) or part not in node:
            return depth
        node = node[part]
    return None


def _insert(tree: dict, path: Path, value):
    """Set value at path in a tree of dicts and lists, creating what is missing (lists grow by index)."""
    node: Any = tree
    for part, nxt in zip(path, path[1:]):
        empty: Any = [] if isinstance(nxt, int) else {}
        if isinstance(part, int):
            while len(node) <= part:
                node.append(None)
            if node[part] is None:
                node[part] = empty
        else:
            node.setdefault(part, empty)
        node = node[part]
    last = path[-1]
    if isinstance(last, int):
        while len(node) <= last:
            node.append(None)
    node[last] = value


def _lookup(tree, path: Path):
    for part in path:
        tree = tree[part]
    return tree


def _prune(node):
    """node without its empty values, which flatten does not count either."""
    if isinstance(node, dict):
        pruned = {key: _prune(value) for key, value in node.items()}
        return {key: value for key, value in pruned.items() if not _is_empty(value)}
    if isinstance(node, list):
        return [_prune(value) for value in node]
    return node


class SeedReport:  # pylint: disable=too-few-public-methods
    """What the round trip keeps, moves to the residual and gets wrong."""

    def __init__(self):
        self.mapped: List[Path] = []
        self.residual: Dict[str, Any] = {}
        self.residual_keys: List[Path] = []
        self.errors: List[str] = []


def check(input_text: str, rendered_text: str) -> SeedReport:
    """Compare a YAML config with the config its seed renders back to."""
    report = SeedReport()
    # BaseLoader keeps every scalar as written: OCUDU reads each scalar as text (lib/support/config_yaml.cpp:133
    # @690d1c25) and does not guess YAML 1.1 types, so the residual is written from the same text.
    given = effective(yaml.load(input_text, Loader=yaml.BaseLoader))
    back_tree = effective(yaml.load(rendered_text, Loader=yaml.BaseLoader))
    align_mobility_cells(given, back_tree)
    align_logical_cells(given, back_tree)
    given_flat, back_flat = flatten(given), flatten(back_tree)

    residual_roots: Dict[Path, None] = {}
    for path, value in given_flat.items():
        if path in back_flat:
            if normalize(value) == normalize(back_flat[path]):
                report.mapped.append(path)
            else:
                report.errors.append(f"{show(path)}: {value!r} becomes {back_flat[path]!r}")
            continue
        depth = _first_missing(path, back_tree)
        if depth is None or isinstance(path[depth], int):
            # A list the round trip shortens (or a value it turns into another shape): not a key
            # without a home but a changed value.
            report.errors.append(f"{show(path)}: {value!r} is dropped from its list")
            continue
        residual_roots.setdefault(path[: depth + 1])
        report.residual_keys.append(path)

    for root in residual_roots:
        _insert(report.residual, root, _prune(_lookup(given, root)))

    for path, value in back_flat.items():
        if path in given_flat:
            continue
        default = _default_for(path, given)
        if default is None or normalize(default) != normalize(value):
            report.errors.append(f"{show(path)}: {value!r} is added, the YAML does not set it")
    return report
