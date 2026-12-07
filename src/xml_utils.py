# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Shared helpers for NETCONF payload values: xmltodict normalisation, rpc-error rendering, capability parsing."""

import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, List, Optional
from urllib.parse import parse_qs


def ensure_list(value: Any) -> List[Any]:
    """Normalise xmltodict output: missing -> [], single -> [x], list -> list."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def timestamp_to_unix_ms(value):
    """Normalise a YANG timestamp leaf to Unix milliseconds as int.

    Used for every union(date-and-time, uint64) timestamp we forward: mobility t1_thres and the
    NTN epochTime / t_service / t_service_start. The gNB's own ISO 8601 parser accepts no timezone
    designator and assumes UTC, so an RFC 3339 value with a 'Z' or a numeric offset cannot be
    passed through verbatim; Unix ms is the one encoding both sides read unambiguously.
    """
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def coerce_xml_value(value):
    """Convert xmltodict scalars to YAML-friendly Python values."""
    # Recursively walk dicts/lists and turn numeric-looking strings into int/float.
    if isinstance(value, dict):
        return {key: coerce_xml_value(val) for key, val in value.items()}
    if isinstance(value, list):
        return [coerce_xml_value(val) for val in value]
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
        try:
            return float(text)
        except ValueError:
            return value
    return value


def extract_bad_element(rpc_error_info):
    """Extract the bad-element name from an RPCError's info field, or None.

    ncclient parses error-info with xmltodict, so info is usually a dict;
    fall back to XML parsing when it arrives as a raw string.
    """
    if not rpc_error_info:
        return None
    if isinstance(rpc_error_info, dict):
        return rpc_error_info.get("bad-element")
    if isinstance(rpc_error_info, str):
        try:
            root = ET.fromstring(rpc_error_info)
            # A found leaf <bad-element> has no children, so it is falsy — use an
            # explicit None check, not `a or b`, or the leaf gets discarded and the
            # namespaceless fallback (which won't match a namespaced element) wins.
            element = root.find(".//{*}bad-element")
            if element is None:
                element = root.find(".//bad-element")
            return element.text if element is not None else None
        except ET.ParseError:
            return None
    return None


# rpc-error tags of a datastore another client holds locked: lock-denied
# answers a lock, in-use an edit or commit (RFC 6241, clauses 7.5 and 8.3.4.1)
_LOCK_CONTENTION_TAGS = ("lock-denied", "in-use")
# Wait before a cycle handler whose edit met such a lock runs again in the same
# connect cycle (O-RAN WG4 M-plane specification, clause 9.1.5: wait and re-attempt)
LOCK_DENIED_RETRY_S = 30.0


def lock_contended(err):
    """True when the rpc-error says another client holds the datastore locked."""
    return any(getattr(e, "tag", None) in _LOCK_CONTENTION_TAGS for e in (getattr(err, "errors", None) or [err]))


def describe_rpc_errors(exc) -> List[str]:
    """Human-readable lines for an RPCError, including aggregate errors.

    An edit touching several invalid nodes yields one rpc-error per node;
    ncclient then raises an aggregate RPCError whose per-error attributes
    are unset (reading them raises AttributeError) — access defensively.
    """
    lines = []
    for err in getattr(exc, "errors", None) or [exc]:
        details = []
        path = getattr(err, "path", None)
        if path:
            details.append(f"path: {path.strip()}")
        bad_element = extract_bad_element(getattr(err, "info", None))
        if bad_element:
            details.append(f"bad-element: {bad_element}")
        message = getattr(err, "message", None) or getattr(err, "tag", None) or str(err)
        lines.append(f"{message} — {', '.join(details)}" if details else str(message))
    return lines


# RFC 6243 with-defaults capability; the URI query string carries the server's
# basic-mode and, optionally, the also-supported modes
WITH_DEFAULTS_CAPABILITY = "urn:ietf:params:netconf:capability:with-defaults:1.0"


def with_defaults_mode(server_capabilities, wanted="report-all") -> Optional[str]:
    """`wanted` when the server's RFC 6243 with-defaults capability lists that mode, else None.

    ncclient validates a requested with-defaults mode against the advertised
    capability before sending anything (WithDefaultsError otherwise), so a
    mode is only requested when it is the basic-mode or among the
    also-supported modes of the capability URI's query string.
    """
    for capability in server_capabilities or ():
        uri, _, query = str(capability).partition("?")
        if uri != WITH_DEFAULTS_CAPABILITY:
            continue
        parameters = parse_qs(query)
        modes = set(parameters.get("basic-mode", []))
        for also_supported in parameters.get("also-supported", []):
            modes.update(mode.strip() for mode in also_supported.split(","))
        return wanted if wanted in modes else None
    return None
