#!/usr/bin/python3

# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""
This module provides RU NETCONF startup sync and forwarder helpers for the O1 adapter.
"""

import asyncio
import copy
import io
import logging
import xml.etree.ElementTree as ET
from contextlib import suppress

from ncclient import manager
from ncclient.transport.errors import AuthenticationError, SessionCloseError, SSHError
from ncclient.xml_ import BASE_NS_1_0, to_ele

from alarm_defs import AlarmId
from ru_config import RuConfig
from state import AppState

SYNC_ALLOWED_NAMESPACES = {
    "urn:ietf:params:xml:ns:netconf:base:1.0",
    "urn:ietf:params:xml:ns:yang:iana-if-type",
    "urn:ietf:params:xml:ns:yang:ietf-interfaces",
    "urn:o-ran:interfaces:1.0",
    "urn:o-ran:performance-management:1.0",
    "urn:o-ran:processing-element:1.0",
    "urn:o-ran:uplane-conf:1.0",
}

# Top-level config nodes under SYNC_ALLOWED_NAMESPACES, by namespace. The adapter fetches only
# these from the source server and the RU. o-ran-interfaces only augments ietf-interfaces' "interfaces".
RU_FORWARD_NODES = {
    "urn:ietf:params:xml:ns:yang:ietf-interfaces": "interfaces",
    "urn:o-ran:performance-management:1.0": "performance-measurement-objects",
    "urn:o-ran:processing-element:1.0": "processing-elements",
    "urn:o-ran:uplane-conf:1.0": "user-plane-configuration",
}


def forward_nodes_filter(implemented_namespaces, base_nodes=()):
    """Subtree filter over base_nodes plus the RU_FORWARD_NODES whose module the server
    implements: netopeer2 rejects the whole get-config if a filter node's module isn't
    installed. Keeps the server's keystore, users and NACM out of the reply."""
    nodes = list(base_nodes)
    nodes += [f'<{node} xmlns="{ns}"/>' for ns, node in RU_FORWARD_NODES.items() if ns in implemented_namespaces]
    # A <filter> element rather than a ("subtree", ...) tuple, which takes a single root node.
    return f'<filter xmlns="{BASE_NS_1_0}" type="subtree">{"".join(nodes)}</filter>'


class RuForwarder:
    """Handle RU NETCONF startup sync and forwarding of source NETCONF updates."""

    def __init__(self, state: AppState, args, alarm_mgr, retry_interval=5):
        self.state = state
        self.args = args
        self.alarm_mgr = alarm_mgr
        # Alarm 1003 (RU NETCONF connection) has a single writer. With
        # --ru_supervise the resident M-plane session owns it: this loop
        # re-sets the alarm unconditionally on every exit and AlarmManager
        # re-emits on a message-text change, so the forwarder's writes
        # would mask a session outage behind their own set/clear churn.
        # Forwarder connect failures are then logged only — no alarm id
        # covers the forwarder while the session owns 1003.
        self.owns_connection_alarm = not getattr(args, "ru_supervise", False)
        self.retry_interval = retry_interval

    def _data_xml_to_edit_config_xml(self, data_xml, include_namespaces=None):
        """Convert NETCONF <data> payload to NETCONF edit-config <config> payload."""
        data_root, prefixed_ns = self._parse_data_xml(data_xml)
        children = list(data_root)
        if include_namespaces is not None:
            allowed_namespaces = set(include_namespaces)
            children = [child for child in children if self._extract_xml_namespace(child.tag) in allowed_namespaces]

        if not children:
            raise ValueError("No top-level config nodes left after filters")

        return self._build_edit_config_xml(children, prefixed_ns)

    @staticmethod
    def _parse_data_xml(data_xml):
        """Parse NETCONF payload and return resolved <data> root with prefixed namespaces."""
        prefixed_ns = {}
        for _, (prefix, uri) in ET.iterparse(io.StringIO(data_xml), events=("start-ns",)):
            if prefix and prefix not in prefixed_ns:
                prefixed_ns[prefix] = uri

        source_root = ET.fromstring(data_xml)
        source_local_name = source_root.tag.split("}", maxsplit=1)[-1]

        if source_local_name == "data":
            return source_root, prefixed_ns

        if source_local_name == "rpc-reply":
            for child in list(source_root):
                if child.tag.split("}", maxsplit=1)[-1] == "data":
                    return child, prefixed_ns
            raise ValueError("Expected NETCONF <data> inside <rpc-reply>")

        raise ValueError(f"Expected NETCONF <data> root, got <{source_local_name}>")

    @staticmethod
    def _extract_xml_namespace(tag):
        """Extract namespace URI from ElementTree tag."""
        if isinstance(tag, str) and tag.startswith("{") and "}" in tag:
            return tag[1:].split("}", maxsplit=1)[0]
        return ""

    @staticmethod
    def _apply_prefixed_namespaces(root, prefixed_ns):
        """Attach prefixed namespace declarations to XML root element."""
        for prefix, uri in prefixed_ns.items():
            root.set(f"xmlns:{prefix}", uri)

    def _build_edit_config_xml(self, children, prefixed_ns):
        """Build NETCONF <config> payload from top-level child elements."""
        netconf_ns = "urn:ietf:params:xml:ns:netconf:base:1.0"
        config_root = ET.Element(f"{{{netconf_ns}}}config")
        self._apply_prefixed_namespaces(config_root, prefixed_ns)
        for child in children:
            config_root.append(copy.deepcopy(child))
        return ET.tostring(config_root, encoding="unicode")

    def _get_forwarded_config_xml(self, ru_session):
        """The RU's config under RU_FORWARD_NODES only, or None if the RU implements none of them."""
        capabilities = RuConfig(ru_session, self.args.ru_datastore).get_module_capabilities_map(strict=True)
        namespaces = {module.get("namespace") for module in capabilities.values()}
        if not namespaces & RU_FORWARD_NODES.keys():
            return None
        filter_ele = to_ele(forward_nodes_filter(namespaces))
        return ru_session.get_config(source=self.args.ru_datastore, filter=filter_ele).data_xml

    async def sync_source_netconf_from_ru(self, source_session):
        """
        One-time bootstrap: apply RU NETCONF running config to source NETCONF server.
        """
        logging.info("Starting one-time RU -> source NETCONF startup sync")
        ru_session = await self.try_connect()
        if ru_session is None:
            logging.warning("Startup sync skipped: unable to connect RU NETCONF server")
            return False

        try:
            ru_data_xml = await asyncio.to_thread(self._get_forwarded_config_xml, ru_session)
            if ru_data_xml is None:
                logging.warning("Startup sync skipped: RU yang-library lists none of the forwarded modules")
                return False
            ru_data_root, prefixed_ns = self._parse_data_xml(ru_data_xml)
            attempted = 0
            applied = 0
            skipped = 0
            for child in list(ru_data_root):
                ns = self._extract_xml_namespace(child.tag)
                local = child.tag.split("}", maxsplit=1)[-1]
                if ns not in SYNC_ALLOWED_NAMESPACES:
                    skipped += 1
                    logging.debug("Startup selective sync skipped '%s' due to namespace filter '%s'", local, ns)
                    continue

                attempted += 1
                try:
                    await asyncio.to_thread(
                        source_session.edit_config,
                        config=self._build_edit_config_xml([child], prefixed_ns),
                        format="xml",
                        target=self.args.datastore,
                        default_operation="merge",
                    )
                    applied += 1
                except Exception as child_err:  # pylint: disable=broad-exception-caught
                    logging.warning("Startup selective sync failed for '%s': %s", local, child_err)

            if applied:
                logging.info(
                    "Startup selective sync completed: applied %d/%d top-level config element(s), "
                    "skipped %d filtered namespace element(s)",
                    applied,
                    attempted,
                    skipped,
                )
                return True
            logging.warning(
                "Startup selective sync did not apply any config (attempted=%d, skipped=%d)", attempted, skipped
            )
            return False
        except (ValueError, ET.ParseError) as e:
            logging.warning("Startup sync failed while converting RU NETCONF payload: %s", e)
            return False
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging.warning("Startup sync failed while applying RU NETCONF payload: %s", e)
            return False
        finally:
            with suppress(Exception):
                ru_session.close_session()

    async def try_connect(self):
        """
        Try to connect to the RU NETCONF server once.
        Returns manager instance if successful, None otherwise
        """
        try:
            # run blocking ncclient call in a background thread
            def connect():
                netconf_manager = manager.connect(
                    host=self.args.ru_netconf_host,
                    port=self.args.ru_netconf_port,
                    username=self.args.ru_netconf_username,
                    password=self.args.ru_netconf_password,
                    hostkey_verify=self.args.ru_hostkey_verify,
                    ssh_config=self.args.ru_ssh_config,
                    allow_agent=False,
                    look_for_keys=False,
                    # timeout=self.retry_interval,
                )
                logging.info("Connected to RU NETCONF server")
                if self.owns_connection_alarm:
                    self.alarm_mgr.clear_alarm(
                        AlarmId.RU_NETCONF_CONNECTION_LOSS,
                        message="RU NETCONF connection restored",
                    )
                return netconf_manager

            return await asyncio.to_thread(connect)

        except (
            SSHError,
            AuthenticationError,
            SessionCloseError,
        ) as e:
            logging.warning("RU NETCONF connection failed: %s", e)
            if self.owns_connection_alarm:
                self.alarm_mgr.set_alarm(
                    AlarmId.RU_NETCONF_CONNECTION_LOSS,
                    message="RU NETCONF connection lost",
                )
            return None

    async def run(self):
        """Main loop for forwarding source NETCONF updates to the RU NETCONF server."""
        while True:
            ru_session = await self.try_connect()
            if ru_session:
                self.state.session_state["ru_nc_connected"] = True
                # acts as sudo: the namespace-filtered payloads go through edit_config, which is not role-gated
                ru_config = RuConfig(ru_session, self.args.ru_datastore)

                while ru_session.connected:
                    try:
                        data_xml = await asyncio.wait_for(self.state.ru_update_queue.get(), timeout=1)
                    except asyncio.TimeoutError:
                        continue

                    try:
                        edit_payload = self._data_xml_to_edit_config_xml(
                            data_xml,
                            include_namespaces=SYNC_ALLOWED_NAMESPACES,
                        )
                        await asyncio.to_thread(ru_config.edit_config, edit_payload, "Forwarded NETCONF config")
                        logging.info("Forwarded NETCONF update to RU")
                    except (ValueError, ET.ParseError) as e:
                        logging.warning("Skipping RU forward update due to payload conversion error: %s", e)
                    except Exception as e:  # pylint: disable=broad-exception-caught
                        logging.warning("Failed forwarding NETCONF update to RU: %s", e)
                        if not ru_session.connected:
                            break
                    finally:
                        self.state.ru_update_queue.task_done()

                with suppress(Exception):
                    ru_session.close_session()

            if self.state.session_state.get("ru_nc_connected"):
                self.state.session_state["ru_nc_connected"] = False

            if self.owns_connection_alarm:
                self.alarm_mgr.set_alarm(
                    AlarmId.RU_NETCONF_CONNECTION_LOSS,
                    message="RU NETCONF connection lost",
                )
            logging.debug("Retrying RU NETCONF forwarder in %s seconds...", self.retry_interval)
            await asyncio.sleep(self.retry_interval)
