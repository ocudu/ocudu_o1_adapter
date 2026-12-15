# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""
This module provides a class `WsRemoteCommands` to handle remote commands via WebSocket.
"""

import asyncio
import json
import logging
from collections import deque
from typing import Any, Deque, Dict

import gnb_process
from interface_versions import InterfaceVersions, REMOTE_CONTROL_REQUEST_VERSION

WS_REPLY_TIMEOUT = 5  # seconds
QUIT_COMMAND = json.dumps({"cmd": "quit"})
# Commands sent without the "version" field, so a gNB of another remote control version still runs them: they take
# no parameters to misread, and the gNB must still report its versions, stream its metrics and restart on a config
# change.
UNVERSIONED_COMMANDS = ("version", "metrics_subscribe", "quit")


def resolve_ws_reply(replies: Dict[str, Deque[asyncio.Future]], msg: str):
    """Hand a gNB command reply to the oldest request still waiting on that command."""
    try:
        data = json.loads(msg)
    except json.JSONDecodeError:
        return
    if not isinstance(data, dict):
        return
    waiting = replies.get(str(data.get("cmd")))
    if waiting:
        future = waiting.popleft()
        # A timed-out request stays queued (cancelled), so a late reply still pops its own slot.
        if not future.done():
            future.set_result(data)


def session_start_command(state) -> str:
    """The first command of a new WS session: quit for a config change the gNB has not restarted for yet (it may
    have read the config file before the change), else the metrics subscription. A gNB process that started after
    the config file was last written has read it, so it needs no quit."""
    state.ws_session_started()
    if (
        state.restart_req
        and state.config_written_at is not None
        and gnb_process.started_after(state.profile, state.config_written_at)
    ):
        logging.info("The gNB started after the last config change, no quit needed")
        state.clear_restart()
    if state.restart_req:
        logging.info("Restart pending, sending quit cmd")
        return QUIT_COMMAND
    return json.dumps({"cmd": "metrics_subscribe"})


def fail_ws_replies(replies: Dict[str, Deque[asyncio.Future]]):
    """Fail every pending request: a new WS session never answers the previous session's commands."""
    for waiting in replies.values():
        for future in waiting:
            if not future.done():
                future.set_exception(ConnectionError("WS session restarted"))
    replies.clear()


# pylint: disable=too-few-public-methods
class WsRemoteCommands:
    """
    A class to handle remote commands via WebSocket.

    Attributes:
        ws_send_queue (queue): The WebSocket send queue.
    """

    def __init__(self, ws_send_queue=None, ws_replies=None):
        self.send_queue = ws_send_queue
        self.replies = ws_replies

    def send_ssb_command(self, ssb_cell_config) -> Any:
        """
        Sends an SSB (Synchronization Signal Block) configuration command.

        Args:
            ssb_cell_config (list): A list of cell configurations for the SSB.
        """
        return self._send_ws_message(
            {
                "cmd": "ssb_set",
                "cells": ssb_cell_config,
            }
        )

    def send_rrm_policy_ratio_command(self, rrm_policy_ratio_config) -> Any:
        """
        Sends an RRM (Radio Resource Management) policy ratio configuration command.

        Args:
            rrm_policy_ratio_config (list): A list of RRM policy ratio configurations.
        """
        return self._send_ws_message(
            {
                "cmd": "rrm_policy_ratio_set",
                "policies": rrm_policy_ratio_config,
            }
        )

    def send_quit_command(self) -> Any:
        """
        Sends a quit command to the server and waits for connection close.

        Returns:
            bool: True if quit command was successful and connection closed properly,
        """
        self.send_queue.put_nowait(QUIT_COMMAND)
        return True

    def send_metrics_subscribe(self) -> Any:
        """Request the gNB to (re-)emit its metric snapshot."""
        return self._send_ws_message({"cmd": "metrics_subscribe"})

    async def request(self, command: Dict) -> dict:
        """Send a command and return the gNB's reply; it carries "error" when the command failed."""
        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self.replies.setdefault(command["cmd"], deque()).append(future)
        self._send_ws_message(command)
        reply = await asyncio.wait_for(future, WS_REPLY_TIMEOUT)
        if "error" in reply:
            logging.warning("gNB rejected %s: %s", command["cmd"], reply["error"])
        return reply

    def _send_ws_message(self, command: Dict) -> Any:
        if command["cmd"] not in UNVERSIONED_COMMANDS:
            command = {**command, "version": REMOTE_CONTROL_REQUEST_VERSION}
        self.send_queue.put_nowait(json.dumps(command))
        return True


async def query_gnb_version(state, interface_versions: InterfaceVersions, ves_messages):
    """Check the gNB's remote control version and announce its version and build hash to the SMO."""
    try:
        reply = await WsRemoteCommands(state.ws_send_queue, state.ws_replies).request({"cmd": "version"})
    except (asyncio.TimeoutError, ConnectionError):
        logging.warning("gNB did not answer the version command")
        return
    # a gNB older than the version command rejects it: it reports no versions
    result = reply.get("result")
    result = result if isinstance(result, dict) and "error" not in reply else {}
    interface_versions.check("remote_control", result.get("remote_control_version"))
    if result.get("app_version"):
        # off the event loop: the PNF registration it may send waits up to the VES POST timeout
        await asyncio.to_thread(ves_messages.set_software_version, result["app_version"], result.get("build_hash"))
