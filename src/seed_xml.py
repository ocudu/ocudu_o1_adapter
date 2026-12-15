# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Writing YAML values into an xmltodict tree for yaml_to_netconf: the leaf shapes the YANG wants and the
record of every write that yaml_to_netconf's pruning keeps."""

import logging
from typing import Any, Dict

# The YANG leaf-lists a YAML list of scalars lands in (e2-extensions.yang addrs/bind_addrs,
# nrcelldu-sib-extensions.yang sib_mapping, gnbcucpfunction-mobility-extensions.yang report_config_refs,
# nrcelldu-prach-extensions.yang ports, nrcelldu-pdsch/pusch-extensions.yang rv_sequence). Every other list
# of scalars is a single leaf holding "[a, b]" (the OFH port ids).
_LEAF_LISTS = frozenset({"addrs", "bind_addrs", "sib_mapping", "report_config_refs", "ports", "rv_sequence"})


def _scalar_to_text(value):
    """Render a YAML scalar the way xmltodict expects it (all element text is a string)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _sd_to_hex(sd):
    """Inverse of netconf_to_yaml.parse_sd: 3GPP SD -> colon-separated hex octets (e.g. 'ff:ff:ff').

    Takes the plain int the adapter renders as well as the quoted '0x...' form a hand-written YAML uses.
    """
    if isinstance(sd, str) and sd.strip().lower().startswith("0x"):
        value = int(sd.strip(), 16)
    else:
        value = int(sd)
    text = f"{value:06x}"
    return ":".join(text[i : i + 2] for i in range(0, 6, 2))


def _split_plmn(plmn):
    """Split a PLMN string into (mcc, mnc). MCC is always 3 digits per 3GPP.

    Returns None if the value is not an unambiguous string (a bare YAML int such as 00101 has already
    been mangled to octal 65 by the loader, so we cannot recover the original digits -- keep the
    scaffold's mcc/mnc in that case).
    """
    if not isinstance(plmn, str) or len(plmn) < 4:
        return None
    return plmn[:3], plmn[3:]


def _write(parent, key, value, written):
    """Assign parent[key] and record the write, so _prune can tell it apart from scaffold filler.

    The overlay mutates the scaffold nodes in place and every node stays reachable for the whole build,
    so the node object itself is a stable handle -- no need to thread XML paths through the overlay.
    """
    parent[key] = value
    written.add((id(parent), key))


def _merge(parent, key, yaml_val, written):
    """Deep-merge a YAML value onto parent[key], mirroring the existing scaffold node's XML shape.

    - dict -> recurse, preserving any scaffold-only leaves (and the @xmlns attr) already under the node
    - list of dicts -> repeated complex elements (rebuilt from scratch)
    - list of scalars -> a bracketed string leaf ('[a, b]') or a leaf-list (repeated elements),
      matching whatever the scaffold already has; a bracketed string when the node is new
    - scalar -> element text
    """
    existing = parent.get(key)

    if isinstance(yaml_val, dict):
        if not isinstance(existing, dict):
            existing = {}
            parent[key] = existing
        for sub_key, sub_val in yaml_val.items():
            _merge(existing, sub_key, sub_val, written)
        return

    if isinstance(yaml_val, list):
        if yaml_val and all(isinstance(item, dict) for item in yaml_val):
            rebuilt = []
            for item in yaml_val:
                node: Dict[str, Any] = {}
                for sub_key, sub_val in item.items():
                    _merge(node, sub_key, sub_val, written)
                rebuilt.append(node)
            _write(parent, key, rebuilt, written)
        elif key in _LEAF_LISTS or isinstance(existing, list):  # YANG leaf-list -> repeated elements
            _write(parent, key, [_scalar_to_text(item) for item in yaml_val], written)
        else:  # OFH port ids and the bracketed-string arrays are single leaves holding "[a, b]"
            _write(parent, key, "[" + ", ".join(_scalar_to_text(item) for item in yaml_val) + "]", written)
        return

    _write(parent, key, _scalar_to_text(yaml_val), written)


def _ensure_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _one_address(value, what):
    """An endpoint holds one address: the YAML may give it alone or as the only entry of a list."""
    if isinstance(value, list):
        if len(value) > 1:
            logging.warning("%s lists %d addresses; an endpoint holds one, the first is used", what, len(value))
        return value[0] if value else None
    return value


def _overlay_endpoint(function, ep_key, written, bind_addr=None, peer_addr=None):
    """Overlay bind/peer addresses onto an EP_* element; returns its attributes, or None if absent."""
    endpoint = function.get(ep_key)
    if not isinstance(endpoint, dict):
        logging.warning("Scaffold has no %s to overlay onto; keeping the scaffold's addresses", ep_key)
        return None

    attrs = endpoint.setdefault("attributes", {})
    bind_addr = _one_address(bind_addr, f"{ep_key} bind address")
    peer_addr = _one_address(peer_addr, f"{ep_key} peer address")
    if bind_addr is not None:
        _write(attrs.setdefault("localAddress", {}), "ipAddress", _scalar_to_text(bind_addr), written)
    if peer_addr is not None:
        _write(attrs, "remoteAddress", _scalar_to_text(peer_addr), written)
    return attrs


def _bind_addr(block, path):
    """Return the bind address of an ngu/f1u socket list; an EP_* endpoint carries exactly one."""
    sockets = block.get("socket") or []
    if len(sockets) > 1:
        logging.warning("%s has %d sockets; only the first one maps onto the endpoint", path, len(sockets))
    return sockets[0].get("bind_addr") if sockets else None


def _overlay_f1u(function, f1u, path, written):
    """Overlay the f1u block at YAML path `path` (socket bind address, GTP-U ports) onto EP_F1U."""
    attrs = _overlay_endpoint(function, "EP_F1U", written, _bind_addr(f1u, path))
    ports = {key: f1u[key] for key in ("bind_port", "peer_port") if key in f1u}
    if ports and attrs is not None:
        # The ports live in an OCUDU extension container, which carries its own namespace: only
        # overlay them when the scaffold already declares it, never invent an unnamespaced one.
        if isinstance(attrs.get("ocudu_ep_f1u_extensions"), dict):
            _merge(attrs, "ocudu_ep_f1u_extensions", ports, written)
        else:
            logging.warning("Scaffold EP_F1U has no ocudu_ep_f1u_extensions; dropping %s", ", ".join(ports))
