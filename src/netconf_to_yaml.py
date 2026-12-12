# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Projection of a 3GPP NRM NETCONF tree onto the OCUDU gNB YAML config subtrees.

Pure functions over the xmltodict-parsed <get-config> payload: each one takes the raw
config dict and returns the plain dicts/lists that the gNB YAML template renders. They
hold no state and perform no I/O.

The reverse direction (gNB YAML -> NETCONF tree) lives in yaml_to_netconf; the
side-effecting half of this forward path (notification loop, restart handling, template
rendering, RU forwarding) lives in config_manager.
"""

import logging
from typing import Any, Dict, List

from mobility_to_yaml import extract_cucp_mobility_config
from xml_utils import ensure_list, timestamp_to_unix_ms

# pylint: disable=logging-fstring-interpolation
# The extraction functions mirror the shape of the NRM tree they walk, so several of them
# are legitimately branch- and local-heavy.
# pylint: disable=too-many-branches,too-many-locals,too-many-statements


# O-RAN ci-compression-method-def enum (o-ran-compression-factors.yang) -> the gNB's ru_ofh compr_method_* value
# (apps/units/flexible_o_du/split_7_2/helpers/ru_ofh_config_cli11_schema.cpp:166 @690d1c25). The gNB's
# "bfp selective", "modulation" and "modulation selective" have no enum.
OFH_COMPRESSION_METHODS = {
    "NO_COMPRESSION": "none",
    "BLOCK_FLOATING_POINT": "bfp",
    "BLOCK_SCALING": "block scaling",
    "U_LAW": "mu law",
}


def parse_sd(sd):
    """Parse a YANG-encoded 3GPP slice differentiator into an integer."""
    # 3GPP SD is 3 octets; YANG model encodes it as colon-separated hex bytes
    # (e.g. "ff:ff:ff"). Strip the separators before parsing as a hex integer.
    return int(sd.replace(":", ""), 16)


def extract_top_level_config(raw_config):
    """Extract top-level identifiers from the 3GPP YANG attributes.

    Extracted keys: gnb_id, gnb_id_bit_length, ran_node_name, gnb_cu_up_id, gnb_du_id.

    gNBId/gNBIdLength are duplicated on every function (CU-CP/CU-UP/DU). Their cross-function
    equality is enforced by the gnb-id-consistency YANG deviation, so we just take the first
    function we find them on.
    """
    header = {}
    managed_element = raw_config.get("data", {}).get("ManagedElement", {})

    for func_key in ("GNBCUCPFunction", "GNBCUUPFunction", "GNBDUFunction"):
        try:
            attrs = managed_element[func_key]["attributes"]
        except (KeyError, TypeError):
            continue
        if "gNBId" in attrs:
            header["gnb_id"] = int(attrs["gNBId"])
        if "gNBIdLength" in attrs:
            header["gnb_id_bit_length"] = int(attrs["gNBIdLength"])
        if "gnb_id" in header and "gnb_id_bit_length" in header:
            break

    try:
        name = managed_element["GNBCUCPFunction"]["attributes"].get("gNBCUName")
        if name:
            header["ran_node_name"] = name
    except (KeyError, TypeError):
        pass

    try:
        cu_up_id = managed_element["GNBCUUPFunction"]["attributes"].get("gNBCUUPId")
        if cu_up_id is not None:
            header["gnb_cu_up_id"] = int(cu_up_id)
    except (KeyError, TypeError):
        pass

    try:
        du_attrs = managed_element["GNBDUFunction"]["attributes"]
        du_id = du_attrs.get("gNBDUId")
        if du_id is not None:
            header["gnb_du_id"] = int(du_id)
    except (KeyError, TypeError):
        pass

    return header


# 3GPP EphemerisInfos leaf -> the gNB's ephemeris key, for each arm of the
# positionVelocity-or-orbital choice. Both arms are all-or-nothing: several of the 3GPP leaves carry
# a default of 0, so a partially-configured arm would silently render as a valid-looking but wrong
# state vector. We only emit an arm when every leaf of it came back from the server.
_ECEF_LEAVES = {
    "positionX": "pos_x",
    "positionY": "pos_y",
    "positionZ": "pos_z",
    "velocityVX": "vel_x",
    "velocityVY": "vel_y",
    "velocityVZ": "vel_z",
}

_ORBITAL_LEAVES = {
    "semiMajorAxis": "semi_major_axis",
    "eccentricity": "eccentricity",
    "periapsis": "periapsis",
    "longitude": "longitude",
    "inclination": "inclination",
    "meanAnomaly": "mean_anomaly",
}


# Leaf-lists under the cell extensions _flow renders: xmltodict gives a single value as a plain scalar.
_FLOW_LEAF_LISTS = ("sib_mapping",)


def _flow(value, key=None):
    """Render a datastore value as YAML flow text: a container as a flow mapping, a list as a flow sequence
    of its entries without their 'id' ordering key, a leaf-list as a flow sequence and a leaf as itself.

    xmltodict cannot tell a one-entry list from a container: a dict with an 'id' key is a list entry (every
    list under the cell extensions is keyed by 'id', no container has one)."""
    if isinstance(value, dict) and "id" in value:
        value = [value]
    if isinstance(value, dict):
        return _flow_mapping({k: _flow(v, k) for k, v in value.items()})
    if isinstance(value, list):
        items = [
            _flow({k: v for k, v in item.items() if k != "id"}) if isinstance(item, dict) else item for item in value
        ]
        return "[" + ", ".join(str(item) for item in items) + "]"
    if key in _FLOW_LEAF_LISTS:
        return f"[{value}]"
    return value


def _flow_mapping(fields):
    """Render a dict as a YAML flow mapping so the template's 2-level loop can emit it.

    Recurses into nested containers, renders an empty (presence) container as {} and skips
    xmltodict attributes such as @xmlns.
    """
    parts = []
    for key, value in fields.items():
        if key.startswith("@"):
            continue
        if isinstance(value, dict):
            value = _flow_mapping(value)
        elif value is None:  # xmltodict parses an empty container to None
            value = "{}"
        parts.append(f"{key}: {value}")
    return "{" + ", ".join(parts) + "}"


def _ephemeris_arm(entry, leaves):
    """Project one arm of the EphemerisInfos choice, or None when it is absent/incomplete."""
    # Each arm is a max-elements-1 list keyed by idx, so unwrap the single entry and drop the key.
    arms = ensure_list(entry)
    if not arms or not all(leaf in arms[0] for leaf in leaves):
        return None
    return {key: arms[0][leaf] for leaf, key in leaves.items()}


def extract_ntn_satellites(raw_config):
    """Build the top-level ntn.satellites list from ManagedElement/NTNFunction.

    One 3GPP EphemerisInfoSet/EphemerisInfos entry becomes one gNB satellite object, which cells
    reference by satellite_idx. The standard leaves carry the ephemeris; propagator_type,
    gateway_location and ta_info come from the OCUDU augment on the same list entry.
    """
    satellites: List[Dict[str, Any]] = []
    try:
        ntn_functions = ensure_list(raw_config["data"]["ManagedElement"]["NTNFunction"])
    except KeyError:
        return satellites

    for ntn_function in ntn_functions:
        for info_set in ensure_list(ntn_function.get("EphemerisInfoSet")):
            for entry in ensure_list(info_set.get("attributes", {}).get("EphemerisInfos")):
                satellite: Dict[str, Any] = {}

                # satelliteId is a zero-padded 5-digit string; the gNB indexes satellites by integer.
                if "satelliteId" in entry:
                    try:
                        satellite["satellite_idx"] = int(entry["satelliteId"])
                    except ValueError as e:
                        logging.warning(f"Skipping NTN satellite with unparsable satelliteId: {e}")
                        continue
                if "epochTime" in entry:
                    satellite["epoch_timestamp"] = timestamp_to_unix_ms(entry["epochTime"])

                ecef = _ephemeris_arm(entry.get("positionVelocity"), _ECEF_LEAVES)
                if ecef:
                    satellite["ephemeris_info_ecef"] = _flow_mapping(ecef)
                orbital = _ephemeris_arm(entry.get("orbital"), _ORBITAL_LEAVES)
                if orbital:
                    satellite["ephemeris_orbital"] = _flow_mapping(orbital)
                if not ecef and not orbital:
                    # A satellite the gNB cannot propagate; emitting it would only produce a config
                    # the gNB rejects, so drop it loudly instead of rendering a broken entry.
                    logging.warning(
                        f"Skipping NTN satellite {entry.get('satelliteId')}: "
                        "neither positionVelocity nor orbital is fully configured"
                    )
                    continue

                # The augment's leaves keep their names: propagator_type is a scalar, while
                # gateway_location / ta_info are sub-containers that render as flow mappings.
                for key, value in (entry.get("ocudu_ntn_satellite_extensions") or {}).items():
                    if key.startswith("@"):  # skip xmltodict namespace attrs (@xmlns)
                        continue
                    satellite[key] = _flow_mapping(value) if isinstance(value, dict) else value

                if satellite:
                    satellites.append(satellite)

    return satellites


def get_du_cell_config(raw_config):
    """
    Extracts the full set of configuration parameters for each DU cell from the raw NETCONF configuration.

    Args:
        raw_config (dict): The raw NETCONF configuration data.

    Returns:
        list: A list of configuration parameters for each DU cell.
    """
    nc_du_cell_config = []
    try:
        if isinstance(raw_config["data"]["ManagedElement"]["GNBDUFunction"]["NRCellDU"], list):
            for cell in raw_config["data"]["ManagedElement"]["GNBDUFunction"]["NRCellDU"]:
                nc_du_cell_config.append(cell)
        else:
            nc_du_cell_config.append(raw_config["data"]["ManagedElement"]["GNBDUFunction"]["NRCellDU"])
    except KeyError as e:
        logging.info(f"Couldn't extract GNBDUFunction/NRCellDU config: {e}")

    for cell in nc_du_cell_config:
        logging.debug(cell)

    return nc_du_cell_config


def extract_cells_config(raw_config):
    """Build the per-cell OFH and DU config lists from the NRCellDU subtree.

    Returns:
        tuple: (ofh_cell_config, du_cell_config) lists, one entry per DU cell.
    """
    # Iterate over DU cell and build extract OFH and DU config values
    ofh_cell_config = []
    du_cell_config = []
    # pylint: disable=too-many-nested-blocks
    for cell in get_du_cell_config(raw_config):
        try:
            nc_cell_extension = cell["attributes"]["ocudu_nrcelldu_extensions"]
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU nrcelldu config extensions: {e}")
            nc_cell_extension = {}

        # Extract custom ocudu extensions
        try:
            # build OFH cell struct
            new_ofh_cell = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_ofh_extensions"].items():
                if "compr_method" in key:
                    value = OFH_COMPRESSION_METHODS.get(value, value)
                if "static_compr_hdr" in key:
                    value = "true" if "STATIC" in value else "false"
                new_ofh_cell[key] = value
            ofh_cell_config.append(new_ofh_cell)
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU OFH config extensions: {e}")

        # build DU cell struct to overwrite common cell_cfg fields with individual values
        new_du_cell: Dict[str, Any] = {}

        try:
            ssb_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_ssb_extensions"].items():
                ssb_fields[key] = value
            new_du_cell["ssb"] = ssb_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU SSB config extensions: {e}")

        try:
            prach_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_prach_extensions"].items():
                prach_fields[key] = value
            new_du_cell["prach"] = prach_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU PRACH config extensions: {e}")

        try:
            tdd_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_tdd_extensions"].items():
                if key == "pattern2":
                    # Optional nested pattern -> emit as a YAML flow mapping for the 2-level template.
                    tdd_fields["pattern2"] = "{" + ", ".join(f"{k}: {v}" for k, v in value.items()) + "}"
                else:
                    tdd_fields[key] = value
            new_du_cell["tdd_ul_dl_cfg"] = tdd_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU TDD config extensions: {e}")

        try:
            pdsch_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_pdsch_extensions"].items():
                if key == "rv_sequence":
                    # Leaf-list: NETCONF returns a list (or a bare scalar for a single entry).
                    # OCUDU expects a flow sequence of integers, e.g. [0, 2, 3, 1].
                    rv_values = value if isinstance(value, list) else [value]
                    value = [int(rv) for rv in rv_values]
                pdsch_fields[key] = value
            new_du_cell["pdsch"] = pdsch_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU PDSCH config extensions: {e}")

        try:
            pusch_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_pusch_extensions"].items():
                if key == "rv_sequence":
                    # Leaf-list: NETCONF returns a list (or a bare scalar for a single entry).
                    # OCUDU expects a flow sequence of integers, e.g. [0, 2, 3, 1].
                    rv_values = value if isinstance(value, list) else [value]
                    value = [int(rv) for rv in rv_values]
                pusch_fields[key] = value
            new_du_cell["pusch"] = pusch_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU PUSCH config extensions: {e}")

        try:
            pucch_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_pucch_extensions"].items():
                pucch_fields[key] = value
            new_du_cell["pucch"] = pucch_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU PUCCH config extensions: {e}")

        try:
            csi_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_csi_extensions"].items():
                csi_fields[key] = value
            new_du_cell["csi"] = csi_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU CSI config extensions: {e}")

        try:
            srs_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_srs_extensions"].items():
                srs_fields[key] = value
            new_du_cell["srs"] = srs_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU SRS config extensions: {e}")

        try:
            # Emit each pdcch sub-container (common, dedicated) as a YAML flow mapping so the
            # template's 2-level loop renders it.
            pdcch_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_pdcch_extensions"].items():
                if value:
                    pdcch_fields[key] = _flow_mapping(value) if isinstance(value, dict) else value
            new_du_cell["pdcch"] = pdcch_fields
        except (KeyError, TypeError) as e:
            logging.warning(f"Couldn't extract OCUDU PDCCH config extensions: {e}")

        try:
            paging_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_paging_extensions"].items():
                paging_fields[key] = value
            new_du_cell["paging"] = paging_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU paging config extensions: {e}")

        try:
            drx_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_drx_extensions"].items():
                drx_fields[key] = value
            new_du_cell["drx"] = drx_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU DRX config extensions: {e}")

        try:
            sched_ext = nc_cell_extension["ocudu_nrcelldu_scheduler_extensions"]
            sched_fields = {}
            if "nof_preselected_newtx_ues" in sched_ext:
                sched_fields["nof_preselected_newtx_ues"] = sched_ext["nof_preselected_newtx_ues"]
            # policy is a choice (qos_sched|rr_sched); emit as a nested YAML flow mapping.
            policy = sched_ext.get("policy")
            if policy:
                qos_sched = policy.get("qos_sched")
                if qos_sched:
                    sched_fields["policy"] = (
                        "{qos_sched: {" + ", ".join(f"{k}: {v}" for k, v in qos_sched.items()) + "}}"
                    )
                elif "rr_sched" in policy:
                    sched_fields["policy"] = "{rr_sched: {}}"
            new_du_cell["scheduler"] = sched_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU scheduler config extensions: {e}")

        try:
            ta_fields = {}
            for key, value in nc_cell_extension["ocudu_nrcelldu_ta_extensions"].items():
                ta_fields[key] = value
            new_du_cell["ta"] = ta_fields
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU TA config extensions: {e}")

        try:
            mcg_ext = nc_cell_extension["ocudu_nrcelldu_mac_cell_group_extensions"]
            # Emit each mac_cell_group sub-container as a YAML flow mapping
            # so the template's 2-level loop renders it.
            mcg_fields = {}
            for key, value in mcg_ext.items():
                if value:
                    mcg_fields[key] = _flow_mapping(value) if isinstance(value, dict) else value
            new_du_cell["mac_cell_group"] = mcg_fields
        except (KeyError, TypeError) as e:
            logging.warning(f"Couldn't extract OCUDU MAC cell group config extensions: {e}")

        try:
            sib_ext = nc_cell_extension["ocudu_nrcelldu_sib_extensions"]
            # Nested containers and lists render as YAML flow collections, so the template's 2-level loop
            # can emit them; the lists' 'id' keys only order the entries in the datastore.
            sib_fields = {key: _flow(value, key) for key, value in sib_ext.items() if not key.startswith("@")}
            new_du_cell["sib"] = sib_fields
        except (KeyError, TypeError) as e:
            logging.warning(f"Couldn't extract OCUDU SIB config extensions: {e}")

        try:
            ntn_ext = nc_cell_extension["ocudu_nrcelldu_ntn_extensions"]
            ntn_fields = {}
            for key, value in ntn_ext.items():
                if key.startswith("@"):  # skip xmltodict namespace attrs (@xmlns)
                    continue
                if key == "t_service":
                    ntn_fields[key] = timestamp_to_unix_ms(value)
                elif key == "sat_switch_with_resync":
                    switch = dict(value)
                    if "t_service_start" in switch:
                        switch["t_service_start"] = timestamp_to_unix_ms(switch["t_service_start"])
                    ntn_fields[key] = _flow_mapping(switch)
                elif key == "ncells":
                    # idx sets the order of the neighbour list; the gNB takes a plain list without it.
                    entries = sorted(ensure_list(value), key=lambda ncell: int(ncell["idx"]))
                    ncells = [{k: v for k, v in ncell.items() if k != "idx"} for ncell in entries]
                    ntn_fields[key] = "[" + ", ".join(_flow_mapping(ncell) for ncell in ncells) + "]"
                elif isinstance(value, dict):
                    # Sub-containers (reference_location, moving_ref_location, polarization, feeder_link)
                    # -> YAML flow mapping so the template's 2-level loop renders them.
                    ntn_fields[key] = _flow_mapping(value)
                elif value is None:
                    # Empty presence container (e.g. <polarization/>): present for the gNB, with no fields.
                    ntn_fields[key] = "{}"
                else:
                    ntn_fields[key] = value
            new_du_cell["ntn"] = ntn_fields
        except KeyError as e:
            logging.debug(f"No OCUDU NTN config extensions for this cell: {e}")

        try:
            for key, value in nc_cell_extension["ocudu_nrcelldu_base_extensions"].items():
                if "scs" in key:
                    value = "".join(filter(str.isdigit, value))
                new_du_cell[key] = value
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU cell base extensions: {e}")

        # Standard attributes. nRTAC/bSChannelBwDL are optional and administrativeState defaults
        # to LOCKED (and may be omitted by get-config), so guard the block and use that default.
        try:
            new_du_cell.update(
                {
                    "pci": cell["attributes"]["nRPCI"],
                    "tac": cell["attributes"]["nRTAC"],
                    "dl_arfcn": cell["attributes"]["arfcnDL"],
                    "channel_bandwidth_MHz": cell["attributes"]["bSChannelBwDL"],
                    "plmn": cell["attributes"]["pLMNInfoList"]["mcc"] + cell["attributes"]["pLMNInfoList"]["mnc"],
                    "enabled": cell["attributes"].get("administrativeState", "LOCKED") != "LOCKED",
                }
            )
        except KeyError as e:
            logging.warning(f"Couldn't extract NRCellDU standard attributes: {e}")
        # cellLocalId is the cell's sector_id: the gNB derives the NCI from gnb_id and sector_id the
        # same way 3GPP TS 38.300 derives it from gNBId and cellLocalId, so the datastore's value is
        # what keeps two cells of one DU apart.
        local_id = cell["attributes"].get("cellLocalId") if isinstance(cell.get("attributes"), dict) else None
        if local_id is not None:
            try:
                new_du_cell.update({"sector_id": int(local_id)})
            except (TypeError, ValueError):
                logging.warning(f"NRCellDU cellLocalId {local_id!r} is not an integer; no sector_id rendered")
        du_cell_config.append(new_du_cell)
    return ofh_cell_config, du_cell_config


def _first_cell_rrm_policy(raw_config):
    """The RRMPolicyRatio attributes of the DU's first cell.

    cell_cfg (plmn, tac, slicing) is one block for the whole DU, so it is read off one cell:
    the first, which is also the only one when NRCellDU is a single element. A multi-cell DU
    parses as a list, which the dict lookup used here before raised a TypeError on.
    """
    cells = raw_config["data"]["ManagedElement"]["GNBDUFunction"]["NRCellDU"]
    if isinstance(cells, list):
        if len(cells) > 1:
            logging.debug(f"{len(cells)} cells; cell_cfg is read off the first one's RRMPolicyRatio")
        cells = cells[0]
    return cells["RRMPolicyRatio"]["attributes"]


def extract_cell_config(raw_config, du_cells=None):
    """Build the common cell_cfg subtree (tac/plmn/slicing) from the DU RRMPolicyRatio."""
    cell_cfg = {}
    try:
        rrm_policy_config = _first_cell_rrm_policy(raw_config)

        plmn = rrm_policy_config["rRMPolicyMemberList"]["mcc"] + rrm_policy_config["rRMPolicyMemberList"]["mnc"]

        tac = 7  # Not present in default YANG model it seems
        if du_cells is not None:
            for cell in du_cells:
                if cell["plmn"] == plmn:
                    tac = cell["tac"]
                    break

        # Build cell config subtree
        cell_cfg = {
            "tac": tac,
            "plmn": plmn,
            "slicing": [
                {
                    "sst": rrm_policy_config["rRMPolicyMemberList"]["sst"],
                    "sd": parse_sd(rrm_policy_config["rRMPolicyMemberList"]["sd"]),
                    "sched_cfg": {
                        "min_prb_policy_ratio": rrm_policy_config["rRMPolicyMinRatio"],
                        "max_prb_policy_ratio": rrm_policy_config["rRMPolicyMaxRatio"],
                    },
                },
            ],
        }

    except (KeyError, TypeError, ValueError) as e:
        logging.warning(f"Couldn't extract OCUDU RRM policy config: {e}")

    return cell_cfg


def extract_ssb_runtime_config(raw_config):
    """Build the per-cell SSB payload sent as a runtime update to the gNB."""
    # Only extract runtime-updateable values
    du_cell_config = []
    for cell in get_du_cell_config(raw_config):
        try:
            nc_cell_extension = cell["attributes"]["ocudu_nrcelldu_extensions"]
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU nrcelldu config extensions: {e}")
            nc_cell_extension = {}

        # build DU cell struct to overwrite common cell_cfg fields with individual values
        new_du_cell = {}
        try:
            for key, value in nc_cell_extension["ocudu_nrcelldu_ssb_extensions"].items():
                value = int(value) if value.isnumeric() else value
                new_du_cell[key] = int(value)
        except KeyError as e:
            logging.warning(f"Couldn't extract OCUDU SSB config extensions: {e}")

        # Extract cell-specific values from standard attributes
        try:
            new_du_cell["plmn"] = cell["attributes"]["pLMNInfoList"]["mcc"] + cell["attributes"]["pLMNInfoList"]["mnc"]
            du_attrs = raw_config["data"]["ManagedElement"]["GNBDUFunction"]["attributes"]
            # NCI = (gNBId << (36 - gNBIdLength)) | cellLocalId per 3GPP TS 38.300.
            new_du_cell["nci"] = (int(du_attrs["gNBId"]) << (36 - int(du_attrs["gNBIdLength"]))) | int(
                cell["attributes"]["cellLocalId"]
            )
        except KeyError as e:
            logging.warning(f"Couldn't extract PLMN and NCI from GNBDUFunction attributes: {e}")
        du_cell_config.append(new_du_cell)

    return du_cell_config


def _nrcellcus_by_cgi(raw_config):
    """Each NRCellCU of the GNBCUCPFunction with its (plmn, nci): the cgi the CU-CP's cell commands take,
    from the cell's first PLMN and NCI = (gNBId << (36 - gNBIdLength)) | cellLocalId per 3GPP TS 38.300.
    An NRCellCU that does not give both is left out."""
    try:
        nc_cucp = raw_config["data"]["ManagedElement"]["GNBCUCPFunction"]
        gnb_id = int(nc_cucp["attributes"]["gNBId"])
        cell_id_shift = 36 - int(nc_cucp["attributes"]["gNBIdLength"])
    except (KeyError, TypeError, ValueError):
        return []

    cells = []
    for nrcellcu in ensure_list(nc_cucp.get("NRCellCU")):
        try:
            attrs = nrcellcu["attributes"]
            plmn_info = ensure_list(attrs["pLMNInfoList"])[0]
            nci = (gnb_id << cell_id_shift) | int(attrs["cellLocalId"])
            cells.append(((plmn_info["mcc"] + plmn_info["mnc"], nci), nrcellcu))
        except (KeyError, IndexError, TypeError, ValueError) as e:
            logging.warning(f"Couldn't read the PLMN and cell id of NRCellCU {nrcellcu.get('id')}: {e!r}")
    return cells


def extract_energy_saving_cells(raw_config):
    """Map each NRCellCU's (plmn, nci) to its CESManagementFunction energySavingControl and DNs.

    Each value is {"control", "ces_dn", "du_dn"}; du_dn is the DN of the NRCellDU with the same
    cellLocalId on this ManagedElement, or None (e.g. on a standalone CU-CP). Cells without a
    CESManagementFunction (or without energySavingControl) are left out.
    """
    try:
        me = raw_config["data"]["ManagedElement"]
        nc_cucp = me["GNBCUCPFunction"]
        gnb_id = int(nc_cucp["attributes"]["gNBId"])
        me_dn = f"ManagedElement={me['id']}"
    except (KeyError, TypeError):
        return {}

    du_dns = {}
    nc_du = me.get("GNBDUFunction")
    if isinstance(nc_du, dict) and int(nc_du.get("attributes", {}).get("gNBId", -1)) == gnb_id:
        for nrcelldu in get_du_cell_config(raw_config):
            du_dns[int(nrcelldu["attributes"]["cellLocalId"])] = (
                f"{me_dn},GNBDUFunction={nc_du['id']},NRCellDU={nrcelldu['id']}"
            )

    cells = {}
    for key, nrcellcu in _nrcellcus_by_cgi(raw_config):
        for ces in ensure_list(nrcellcu.get("CESManagementFunction")):
            control = (ces.get("attributes") or {}).get("energySavingControl")
            if control:
                cells[key] = {
                    "control": control,
                    "ces_dn": f"{me_dn},GNBCUCPFunction={nc_cucp['id']},NRCellCU={nrcellcu['id']},"
                    f"CESManagementFunction={ces['id']}",
                    "du_dn": du_dns.get(int(nrcellcu["attributes"]["cellLocalId"])),
                }
                break
    return cells


def all_cells_energy_saving(raw_config):
    """Whether every NRCellCU has energySavingControl toBeEnergySaving; False without any cell."""
    try:
        nof_cells = len(ensure_list(raw_config["data"]["ManagedElement"]["GNBCUCPFunction"].get("NRCellCU")))
    except (KeyError, TypeError, AttributeError):
        return False
    cells = extract_energy_saving_cells(raw_config).values()
    return 0 < nof_cells == len(cells) and all(cell["control"] == "toBeEnergySaving" for cell in cells)


def _nrcellcu_state(nrcellcu):
    """The (admin_state, cell_barred) an NRCellCU carries in ocudu_nrcellcu_extensions, a leaf that is not
    set at OCUDU's default; None for a cell without the extension. The extension is a presence container,
    so a cell that carries it with both leaves at their defaults comes with an empty element."""
    attrs = nrcellcu.get("attributes") or {}
    if "ocudu_nrcellcu_extensions" not in attrs:
        return None
    ext = attrs["ocudu_nrcellcu_extensions"]
    ext = ext if isinstance(ext, dict) else {}
    return str(ext.get("admin_state", "unlocked")), str(ext.get("cell_barred", "false"))


def extract_logical_cells(raw_config):
    """Build cu_cp.logical_cells from the NRCellCU objects: each cell's sector_id (its cellLocalId) with its
    admin_state and cell_barred, ordered by sector_id.

    Nothing is rendered while no NRCellCU carries ocudu_nrcellcu_extensions, so a datastore without it
    renders the config it rendered before. Once one does, the list names every NRCellCU, a cell without
    the extension at OCUDU's defaults, and on a ManagedElement that also holds this gNB's GNBDUFunction
    the cells of that DU as well: the CU-CP takes a non-empty list as the set of cells it may activate,
    and keeps a cell a DU reports outside it locked (lib/cu_cp/logical_cell_manager.cpp:106 @690d1c25).
    """
    try:
        me = raw_config["data"]["ManagedElement"]
        nc_cucp = me["GNBCUCPFunction"]
    except (KeyError, TypeError):
        return []

    states = {}
    declared = False
    for nrcellcu in ensure_list(nc_cucp.get("NRCellCU")):
        try:
            local_id = int(nrcellcu["attributes"]["cellLocalId"])
        except (KeyError, TypeError, ValueError):
            continue
        state = _nrcellcu_state(nrcellcu)
        declared = declared or state is not None
        states[local_id] = state or ("unlocked", "false")
    if not declared:
        return []

    nc_du = me.get("GNBDUFunction")
    try:
        same_gnb = isinstance(nc_du, dict) and int(nc_du["attributes"]["gNBId"]) == int(nc_cucp["attributes"]["gNBId"])
    except (KeyError, TypeError, ValueError):
        same_gnb = False
    if same_gnb:
        for nrcelldu in get_du_cell_config(raw_config):
            try:
                states.setdefault(int(nrcelldu["attributes"]["cellLocalId"]), ("unlocked", "false"))
            except (KeyError, TypeError, ValueError):
                continue

    return [
        {"sector_id": local_id, "admin_state": admin_state, "cell_barred": cell_barred}
        for local_id, (admin_state, cell_barred) in sorted(states.items())
    ]


def extract_cell_states(raw_config):
    """Map the (plmn, nci) of each NRCellCU that carries ocudu_nrcellcu_extensions to the state it asks
    for: {"locked": bool, "barred": bool}."""
    cells = {}
    for key, nrcellcu in _nrcellcus_by_cgi(raw_config):
        state = _nrcellcu_state(nrcellcu)
        if state is not None:
            cells[key] = {"locked": state[0].lower() == "locked", "barred": state[1].lower() == "true"}
    return cells


def extract_rrm_policy_ratio_config(raw_config):
    """Build the RRM policy ratio payload sent as a runtime update to the gNB."""
    cfg = {}
    try:
        rrm_policy_config = _first_cell_rrm_policy(raw_config)

        # Build config subtree
        cfg = {
            "resourceType": rrm_policy_config["resourceType"],
            "rRMPolicyMemberList": [
                {
                    "plmn": rrm_policy_config["rRMPolicyMemberList"]["mcc"]
                    + rrm_policy_config["rRMPolicyMemberList"]["mnc"],
                    "sst": int(rrm_policy_config["rRMPolicyMemberList"]["sst"]),
                    "sd": parse_sd(rrm_policy_config["rRMPolicyMemberList"]["sd"]),
                },
            ],
            "min_prb_policy_ratio": int(rrm_policy_config["rRMPolicyMinRatio"]),
            "max_prb_policy_ratio": int(rrm_policy_config["rRMPolicyMaxRatio"]),
            "dedicated_ratio": int(rrm_policy_config["rRMPolicyDedicatedRatio"]),
        }

    except (KeyError, TypeError, ValueError) as e:
        logging.warning(f"Couldn't extract OCUDU RRM policy config: {e}")

    return cfg


def extract_cucp_config(raw_config, du_cells=None):
    """Build the cu_cp subtree (amf, e1ap/f1ap binds, mobility) from GNBCUCPFunction."""
    cucp_config = {}
    try:

        nc_cucp_config = raw_config["data"]["ManagedElement"]["GNBCUCPFunction"]
        logging.debug(nc_cucp_config)

        plmn = nc_cucp_config["attributes"]["pLMNId"]["mcc"] + nc_cucp_config["attributes"]["pLMNId"]["mnc"]

        try:
            tac = nc_cucp_config["ocudu_gnbcucpfunction_extensions"]["nRTAC"]
        except (KeyError, TypeError):
            tac = 7
            if du_cells is not None:
                for cell in du_cells:
                    if cell["plmn"] == plmn:
                        tac = cell["tac"]
                        break

        tai_slice_support_list = [{"sst": 1}]  # Default if RRMPolicyRatio is absent
        try:
            nc_rrm_members = nc_cucp_config["RRMPolicyRatio"]["attributes"]["rRMPolicyMemberList"]
            if not isinstance(nc_rrm_members, list):
                nc_rrm_members = [nc_rrm_members]
            tai_slice_support_list = []
            for member in nc_rrm_members:
                tai_slice_support_list.append({"sst": int(member["sst"]), "sd": parse_sd(member["sd"])})
        except (KeyError, ValueError) as e:
            logging.warning(f"Couldn't extract tai_slice_support_list from GNBCUCPFunction RRMPolicyRatio: {e}")

        supported_tracking_areas = [
            {
                "tac": tac,
                "plmn_list": [
                    {
                        "plmn": plmn,
                        "tai_slice_support_list": tai_slice_support_list,
                    }
                ],
            }
        ]

        # Build AMF config subtree. The tracking areas are rendered even without an EP_NgC, which only
        # leaves the AMF addresses at OCUDU's defaults: without them a gNB derives its tracking areas from
        # its cells with slice sst 1 only (apps/gnb/gnb.cpp:270 @690d1c25), and a CU keeps OCUDU's
        # built-in TAC 7 / PLMN 00101 (apps/units/o_cu_cp/cu_cp/cu_cp_unit_config.h:64 @690d1c25).
        amf: Dict[str, Any] = {}
        ngc = nc_cucp_config.get("EP_NgC")
        ngc_attrs = (ngc.get("attributes") or {}) if isinstance(ngc, dict) else {}
        if ngc_attrs:
            amf["addrs"] = ngc_attrs["remoteAddress"]
            amf["bind_addrs"] = ngc_attrs["localAddress"]["ipAddress"]
        amf["supported_tracking_areas"] = supported_tracking_areas
        # The OCUDU EP_NgC extension mirrors the remaining flat cu_cp.amf.* knobs (port,
        # bind_interface, SCTP tuning, no_core, timeouts)
        for field, value in (ngc_attrs.get("ocudu_ep_ngc_extensions") or {}).items():
            if not field.startswith("@"):  # skip xmltodict namespace attrs (@xmlns)
                amf[field] = value
        cucp_config["amf"] = amf

        # Top-level cu_cp scalars. Every scalar leaf of the GNBCUCPFunction extension maps onto a
        # cu_cp key of the same name, so they are forwarded by shape rather than by name: the
        # sub-blocks (log, metrics, pcap, remote_control) are containers and are handled elsewhere,
        # and nRTAC is the one scalar that is consumed above instead of rendered.
        cucp_ext = nc_cucp_config.get("ocudu_gnbcucpfunction_extensions") or {}
        for field, value in cucp_ext.items():
            if field == "nRTAC" or field.startswith("@") or isinstance(value, (dict, list)):
                continue
            cucp_config[field] = value

        # cu_cp.rrc mirrors the OCUDU GNBCUCPFunction rrc container one-for-one.
        rrc = cucp_ext.get("rrc")
        if rrc:
            cucp_config["rrc"] = {k: v for k, v in rrc.items() if not k.startswith("@")}

        # cu_cp.security mirrors the OCUDU GNBCUCPFunction security container one-for-one.
        security = cucp_ext.get("security")
        if security:
            cucp_config["security"] = {k: v for k, v in security.items() if not k.startswith("@")}

        # cu_cp.xnap: the timers; the Xn gateways are not in the model.
        xnap = cucp_ext.get("xnap")
        if xnap:
            cucp_config["xnap"] = {k: v for k, v in xnap.items() if not k.startswith("@")}

        for ep, key, ext_key in (
            ("EP_E1", "e1ap", "ocudu_ep_e1_extensions"),
            ("EP_F1C", "f1ap", "ocudu_ep_f1c_extensions"),
        ):
            try:
                ep_attrs = nc_cucp_config[ep]["attributes"]
                cucp_config[key] = {"bind_addrs": ep_attrs["localAddress"]["ipAddress"]}
            except KeyError:
                continue
            # The OCUDU endpoint extension mirrors the rest of cu_cp.e1ap / cu_cp.f1ap (procedure_timeout)
            for field, value in (ep_attrs.get(ext_key) or {}).items():
                if not field.startswith("@"):
                    cucp_config[key][field] = value
    except KeyError as e:
        logging.warning(f"Couldn't extract CU-CP config: {e}")

    try:
        mobility = extract_cucp_mobility_config(raw_config)
        if mobility:
            cucp_config["mobility"] = mobility
    except (KeyError, ValueError, TypeError) as e:
        logging.warning(f"Couldn't extract CU-CP mobility config: {e}")

    logical_cells = extract_logical_cells(raw_config)
    if logical_cells:
        cucp_config["logical_cells"] = logical_cells

    return cucp_config


def extract_cuup_config(raw_config):
    """Build the cu_up subtree (plmn_list, e1ap, ngu/f1u sockets, warn_on_drop, test_mode) from GNBCUUPFunction."""
    cuup_config: Dict[str, Any] = {}
    try:
        nc_cuup = raw_config["data"]["ManagedElement"]["GNBCUUPFunction"]
    except KeyError:
        return cuup_config

    try:
        # pLMNInfoList is keyed by mcc/mnc/sd/sst, so a multi-slice PLMN repeats once per
        # slice; the CU-UP wants the distinct PLMN IDs (fromkeys dedupes, keeping order).
        plmn_infos = ensure_list(nc_cuup["attributes"]["pLMNInfoList"])
        cuup_config["plmn_list"] = list(dict.fromkeys(info["mcc"] + info["mnc"] for info in plmn_infos))
    except KeyError as e:
        logging.warning(f"Couldn't extract CU-UP PLMN list: {e}")

    try:
        attrs = nc_cuup["EP_E1"]["attributes"]
        cuup_config["e1ap"] = {
            "gateways": [
                {
                    "addrs": attrs["remoteAddress"],
                    "bind_addrs": attrs["localAddress"]["ipAddress"],
                }
            ]
        }
    except KeyError:
        pass

    for ep, key in (("EP_NgU", "ngu"), ("EP_F1U", "f1u")):
        try:
            attrs = nc_cuup[ep]["attributes"]
            cuup_config[key] = {"socket": [{"bind_addr": attrs["localAddress"]["ipAddress"]}]}
        except KeyError:
            continue
        if ep == "EP_NgU" and "no_core" in (attrs.get("ocudu_ep_ngu_extensions") or {}):
            cuup_config[key]["no_core"] = attrs["ocudu_ep_ngu_extensions"]["no_core"]
        # F1-U carries optional GTP-U bind/peer UDP ports (OCUDU EP_F1U extension). When
        # absent the gNB applies its own default (2152), so only emit them when set.
        if ep == "EP_F1U":
            ports = attrs.get("ocudu_ep_f1u_extensions") or {}
            if "bind_port" in ports:
                cuup_config[key]["bind_port"] = ports["bind_port"]
            if "peer_port" in ports:
                cuup_config[key]["peer_port"] = ports["peer_port"]
        # NG-U GTP-U tuning (OCUDU EP_NgU extension), mapped 1:1 to cu_up.ngu.gtpu.
        if ep == "EP_NgU":
            gtpu = (attrs.get("ocudu_ep_ngu_extensions") or {}).get("gtpu")
            if gtpu:
                cuup_config[key]["gtpu"] = {k: v for k, v in gtpu.items() if not k.startswith("@")}

    cuup_ext = nc_cuup.get("ocudu_gnbcuupfunction_extensions") or {}
    if "warn_on_drop" in cuup_ext:
        cuup_config["warn_on_drop"] = cuup_ext["warn_on_drop"]
    test_mode = cuup_ext.get("ocudu_gnbcuupfunction_testmode_extensions")
    if test_mode:
        cuup_config["test_mode"] = test_mode

    return cuup_config


def extract_perf_metric_jobs(raw_config) -> dict:
    """Walk ManagedElement/<NF>/PerfMetricJob and return id -> normalised job dict
    (administrativeState, performanceMetrics list, granularityPeriod int, streamTarget,
    fileReportingPeriod int or None, nf_key, nf_id, nf_instance_id, plmn_id)."""
    jobs: dict = {}
    managed_element = raw_config.get("data", {}).get("ManagedElement", {}) or {}
    nf_instance_id = managed_element.get("@id") or managed_element.get("id") or "unknown"
    for nf_key in ("GNBDUFunction", "GNBCUCPFunction", "GNBCUUPFunction"):
        nf = managed_element.get(nf_key)
        if not nf:
            continue
        plmn_attrs = (nf.get("attributes", {}) or {}).get("pLMNId", {}) or {}
        plmn_id = (plmn_attrs.get("mcc") or "") + (plmn_attrs.get("mnc") or "")
        for entry in ensure_list(nf.get("PerfMetricJob")):
            job_id = entry.get("id")
            if not job_id:
                continue
            attrs = entry.get("attributes", {}) or {}
            try:
                granularity = int(attrs.get("granularityPeriod", 1))
            except (TypeError, ValueError):
                granularity = 1
            try:
                file_period = int(attrs["fileReportingPeriod"])
            except (KeyError, TypeError, ValueError):
                file_period = None
            jobs[job_id] = {
                "administrativeState": attrs.get("administrativeState", "LOCKED"),
                "performanceMetrics": ensure_list(attrs.get("performanceMetrics")),
                "granularityPeriod": granularity,
                "streamTarget": attrs.get("streamTarget"),
                "fileReportingPeriod": file_period,
                "nf_key": nf_key,
                "nf_id": nf.get("id"),
                "nf_instance_id": nf_instance_id,
                "plmn_id": plmn_id,
            }
    return jobs


def active_job_ids(jobs: dict) -> set:
    """Return the ids of the PerfMetricJobs that are unlocked and report by stream or by file."""
    return {
        jid
        for jid, job in jobs.items()
        if job.get("administrativeState") == "UNLOCKED" and (job.get("streamTarget") or job.get("fileReportingPeriod"))
    }
