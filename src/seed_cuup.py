# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""The cu_up part of yaml_to_netconf: the GNBCUUPFunction PLMNs, the E1 / NG-U / F1-U endpoints and the
extension leaves."""

import copy
import logging

from seed_xml import _bind_addr, _ensure_list, _merge, _overlay_endpoint, _overlay_f1u, _split_plmn, _write


def _overlay_cuup_plmns(gnbcuup, plmn_list, written):
    """The CU-UP's pLMNInfoList: one entry per PLMN, each with the slice keys of the scaffold's first entry
    (the list is keyed by mcc/mnc/sd/sst; the forward path renders the distinct PLMNs)."""
    attrs = gnbcuup.setdefault("attributes", {})
    template = next(iter(_ensure_list(attrs.get("pLMNInfoList"))), None)
    if template is None:
        logging.warning("Scaffold GNBCUUPFunction has no pLMNInfoList; dropping cu_up.plmn_list")
        return
    entries = []
    for plmn in plmn_list:
        split = _split_plmn(plmn)
        if split is None:
            logging.warning('cu_up.plmn_list entry %r is not an unambiguous string; quote it (e.g. - "00101")', plmn)
            continue
        entries.append(dict(copy.deepcopy(template), mcc=split[0], mnc=split[1]))
    if entries:
        _write(attrs, "pLMNInfoList", entries, written)


def overlay_cuup(cu_up, gnbcuup, written, ngu_default_bind="127.0.0.1"):
    """Overlay the cu_up block of a srsRAN YAML config onto a scaffold GNBCUUPFunction element, in place."""
    e1ap = cu_up.get("e1ap") or {}
    if e1ap:
        # The adapter renders e1ap as a 'gateways' list; a hand-written CU-UP YAML uses the flat form.
        gateway = (e1ap.get("gateways") or [e1ap])[0]
        _overlay_endpoint(gnbcuup, "EP_E1", written, gateway.get("bind_addrs"), gateway.get("addrs"))

    ngu = cu_up.get("ngu") or {}
    if ngu:  # no remoteAddress: the N3/NG-U peer (UPF) is signalled by the core
        bind = _bind_addr(ngu, "cu_up.ngu") if ngu.get("socket") else ngu_default_bind
        attrs = _overlay_endpoint(gnbcuup, "EP_NgU", written, bind)
        ngu_ext = {key: ngu[key] for key in ("no_core", "gtpu") if key in ngu}
        if ngu_ext and attrs is not None:
            attrs.setdefault("ocudu_ep_ngu_extensions", {"@xmlns": "urn:ocudu-gnbcuupfunction-extension:1.0"})
            _merge(attrs, "ocudu_ep_ngu_extensions", ngu_ext, written)

    f1u = cu_up.get("f1u") or {}
    if f1u:  # no remoteAddress either: the F1-U peer is learned via F1AP signaling
        _overlay_f1u(gnbcuup, f1u, "cu_up.f1u", written)

    ext = gnbcuup.get("ocudu_gnbcuupfunction_extensions")
    if "warn_on_drop" in cu_up:
        if isinstance(ext, dict):
            _merge(ext, "warn_on_drop", cu_up["warn_on_drop"], written)
        else:
            logging.warning("Scaffold GNBCUUPFunction has no extension container; dropping cu_up.warn_on_drop")

    test_mode = cu_up.get("test_mode")
    if test_mode:
        if isinstance(ext, dict):
            _merge(ext, "ocudu_gnbcuupfunction_testmode_extensions", test_mode, written)
        else:
            logging.warning("Scaffold GNBCUUPFunction has no extension container; dropping cu_up.test_mode")

    for key in cu_up:
        if key not in ("plmn_list", "e1ap", "ngu", "f1u", "warn_on_drop", "test_mode"):
            logging.warning("Ignoring unrecognised cu_up key %r", key)
