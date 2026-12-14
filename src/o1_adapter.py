#!/usr/bin/python3

# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""
This module provides an O1 adapter for OCUDU, which manages and updates the configuration of a gNB / CU / DU .
It includes functionalities for retrieving configurations, detecting changes,
updating runtime configurations and triggering full restarts if necessary.

Usage:
    This module can be executed as a standalone script.
"""

# pylint: disable=logging-fstring-interpolation,too-many-lines

import argparse
import asyncio
import logging
import os
import signal
import ssl
import threading
from contextlib import suppress

import websockets
import yaml
from flask import Flask, jsonify
from ncclient import manager
from ncclient.transport.errors import AuthenticationError, SessionCloseError, SSHError, SSHUnknownHostError, TLSError

from alarm_defs import ALARM_DEFINITIONS, AlarmId
from alarm_manager import AlarmEvent, AlarmManager
from config_manager import ConfigManager
from interface_versions import InterfaceVersions
from metrics_monitor import MetricsMonitor, MetricsThresholds
from mplane_session import du_facing_loops_enabled, MplaneSession
from password_files import read_password_files
from peer_verification import add_peer_verification_arguments, setup_peer_verification
from pm_files import PmFiles
from pm_metrics import PmMetrics
from ptp_monitor import ptp_health_checker_consumer, ptp_log_monitor
from remote_commands import fail_ws_replies, query_gnb_version, QUIT_COMMAND, resolve_ws_reply, session_start_command
from rpc_log import add_rpc_log_argument, enable_rpc_log
from ru_config import ROLE_SUDO, ROLES
from ru_fm_bridge import RuFaultBridge
from ru_forwarder import RuForwarder
from ru_pm_bridge import RuPmBridge
from ru_provisioner import load_provision_config, record_ru_info, ru_status, RuProvisioner
from ssh_algorithms import restrict_ssh_algorithms
from state import AppState
from ves import VesMessages

# Flask app
app = Flask(__name__)

RETRY_INTERVAL = 5  # seconds


def configure_app(state: AppState, auto_heal=False, ru_supervised=False, ru_provisioning=False):
    """
    Configures the given Flask application with specific routes for health checks and state management.

    Args:
        app (Flask): The Flask application instance to configure.
        auto_heal (bool, optional): Flag to enable automatic healing by resetting the restart request. Defaults to False
        ru_supervised (bool, optional): The adapter holds a supervised M-plane session (--ru_supervise); adds the
            /ru routes.
        ru_provisioning (bool, optional): The adapter provisions the O-RU (--ru_provision_config).

    Returns:
        Flask: The configured Flask application instance.

    Routes:
        /config-healthy (GET): Checks the configuration health. If `auto_heal` is enabled and a restart is required,
            it resets the restart request and returns a failure response.
        /status (GET): Provides a simple health check of the O1 adapter,
            always returning success if the service is reachable.
        /restarted (POST): Resets the restart request state and returns a success response.
        /ru/status (GET): With --ru_supervise, the O-RU as the M-plane session sees it: the session state, the
            provisioner's outcome for this connect cycle and whether the O-RU is ready (ru_provisioner.ru_status).
        /ru/ready (GET): The same body, 200 when the O-RU is ready and 503 otherwise, for a startup or
            readiness probe of whatever must wait for the O-RU (a DU starting its fronthaul stream).
    """

    @app.route("/config-healthy")
    def get_config_healthy():
        # Config health check
        if state.restart_req:
            if auto_heal:
                state.clear_restart()
            return (
                jsonify({"success": "NOK"}),
                400,
            )
        return jsonify({"success": "OK"})

    @app.route("/status", methods=["GET"])
    def get_status():
        # Simple health-check of the O1 adapter itself
        # Always return success if the service is reachable
        return jsonify({"success": "OK"})

    @app.route("/restarted", methods=["POST"])
    def reset_state():
        state.clear_restart()
        return jsonify({"success": "OK"})

    if ru_supervised:

        @app.route("/ru/status", methods=["GET"])
        def get_ru_status():
            return jsonify(ru_status(state.session_state, state.ru_provision, ru_provisioning, state.ru_info))

        @app.route("/ru/ready", methods=["GET"])
        def get_ru_ready():
            status = ru_status(state.session_state, state.ru_provision, ru_provisioning, state.ru_info)
            return jsonify(status), 200 if status["ready"] else 503

    return app


async def try_connect(args, alarm_mgr):
    """
    Try to connect to the NETCONF server once.
    Returns manager instance if successful, None otherwise
    """
    try:

        def connect():
            if args.netconf_tls:
                cert_dir = args.netconf_tls_cert_dir
                m = manager.connect_tls(
                    host=args.netconf_host,
                    port=args.netconf_tls_port,
                    keyfile=os.path.join(cert_dir, "client.key"),
                    certfile=os.path.join(cert_dir, "client.crt"),
                    ca_certs=os.path.join(cert_dir, "ca.crt"),
                    protocol=ssl.PROTOCOL_TLS_CLIENT,
                    check_hostname=False,
                    timeout=RETRY_INTERVAL,
                )
            else:
                m = manager.connect(
                    host=args.netconf_host,
                    port=args.netconf_port,
                    username=args.netconf_username,
                    password=args.netconf_password,
                    hostkey_verify=args.netconf_hostkey_verify,
                    ssh_config=args.netconf_ssh_config,
                    allow_agent=False,
                    look_for_keys=False,
                    timeout=RETRY_INTERVAL,
                )
            logging.info("Connected to NETCONF server")
            alarm_mgr.clear_alarm(
                AlarmId.NETCONF_CONNECTION_LOSS,
                message="NETCONF connection restored",
            )
            return m

        return await asyncio.to_thread(connect)
    except AuthenticationError as e:
        logging.warning(f"NETCONF authentication failed for user '{args.netconf_username}': {e}")
        alarm_mgr.set_alarm(AlarmId.NETCONF_CONNECTION_LOSS, message="NETCONF connection lost")
        return None
    except SSHUnknownHostError as e:
        logging.warning(f"NETCONF unknown host key for {args.netconf_host}: {e}")
        alarm_mgr.set_alarm(AlarmId.NETCONF_CONNECTION_LOSS, message="NETCONF connection lost")
        return None
    except SessionCloseError as e:
        logging.warning(f"NETCONF session closed unexpectedly while connecting to {args.netconf_host}: {e}")
        alarm_mgr.set_alarm(AlarmId.NETCONF_CONNECTION_LOSS, message="NETCONF connection lost")
        return None
    except SSHError as e:
        logging.warning(f"NETCONF SSH error while connecting to {args.netconf_host}:{args.netconf_port}: {e}")
        alarm_mgr.set_alarm(AlarmId.NETCONF_CONNECTION_LOSS, message="NETCONF connection lost")
        return None
    except TLSError as e:
        logging.warning(f"NETCONF TLS error while connecting to {args.netconf_host}:{args.netconf_tls_port}: {e}")
        alarm_mgr.set_alarm(AlarmId.NETCONF_CONNECTION_LOSS, message="NETCONF connection lost")
        return None


async def netconf_main(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    state: AppState, args, alarm_mgr, ru_forwarder=None, ves_messages=None, mplane_session=None
):
    """
    Main loop for managing the NETCONF connection.
    """
    startup_ru_sync_done = False
    while True:
        netconf_session = await try_connect(args, alarm_mgr)
        if netconf_session:
            state.session_state["nc_connected"] = True
            stop_event = asyncio.Event()

            if ru_forwarder and not startup_ru_sync_done:
                await ru_forwarder.sync_source_netconf_from_ru(netconf_session)
                startup_ru_sync_done = True

            writer = ConfigManager(
                state,
                netconf_session,
                args.datastore,
                args.config,
                args.template,
                args.ru_forward,
                profile=args.profile,
                ves=ves_messages,
                mplane=mplane_session,
                alarm_mgr=alarm_mgr,
            )
            worker = asyncio.create_task(writer.run(stop_event))
            writer.write_full_config(None)

            # Monitor connection in main loop
            while netconf_session.connected:
                await asyncio.sleep(2)

            logging.info("Connection dropped (main loop)")
            state.session_state["nc_connected"] = False
            alarm_mgr.set_alarm(
                AlarmId.NETCONF_CONNECTION_LOSS,
                message="NETCONF connection lost",
            )
            stop_event.set()
            await worker

        logging.debug(f"Retrying in {RETRY_INTERVAL} seconds...")
        await asyncio.sleep(RETRY_INTERVAL)


async def _run_ws_session(ws, state: AppState, pm_metrics: PmMetrics, interface_versions, ves_messages):
    """Drive one WS connection's sender/receiver/keepalive tasks until one of them exits."""
    logging.debug(f"Clearing {state.ws_send_queue.qsize()} pending WS messages")
    while not state.ws_send_queue.empty():
        state.ws_send_queue.get_nowait()
        state.ws_send_queue.task_done()
    fail_ws_replies(state.ws_replies)

    state.ws_send_queue.put_nowait(session_start_command(state))
    version_task = asyncio.create_task(query_gnb_version(state, interface_versions, ves_messages))

    # Sender task: push messages from queue to WS
    async def sender():
        while True:
            msg = await state.ws_send_queue.get()
            try:
                await ws.send(msg)
            except websockets.exceptions.ConnectionClosed:
                break
            logging.debug(f"TXed WS: {msg}")
            if msg == QUIT_COMMAND:  # done once a restarted gNB opens a new session (ws_session_started)
                state.quit_sent()

    # Receiver task: print WS incoming messages
    async def receiver():
        try:
            async for msg in ws:
                resolve_ws_reply(state.ws_replies, msg)
                await pm_metrics.handle_ws_message(msg)
        except websockets.exceptions.ConnectionClosed:
            pass

    async def keepalive():
        while True:
            try:
                pong_waiter = await ws.ping()
                await asyncio.wait_for(pong_waiter, timeout=5)
            except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                break
            await asyncio.sleep(5)

    tasks = [asyncio.create_task(sender()), asyncio.create_task(receiver()), asyncio.create_task(keepalive())]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

    pending.add(version_task)
    for task in pending:
        task.cancel()

    for task in pending:
        with suppress(asyncio.CancelledError):
            await task

    for task in done:
        exc = task.exception()
        if exc:
            raise exc


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
async def ws_handler(state: AppState, args, alarm_mgr, pm_metrics: PmMetrics, interface_versions, ves_messages):
    """WebSocket handler main loop."""
    while True:
        try:
            async with websockets.connect(
                f"ws://{args.ws_host}:{args.ws_port}",
                ping_interval=5,
                ping_timeout=5,
            ) as ws:
                logging.info("Connected to WebSocket server")
                state.session_state["ws_connected"] = True
                state.ws_connects += 1
                alarm_mgr.clear_alarm(
                    AlarmId.REMOTE_CONTROL_CONNECTION_LOSS,
                    message="WS connection restored",
                )
                await _run_ws_session(ws, state, pm_metrics, interface_versions, ves_messages)

        except (
            OSError,
            websockets.exceptions.ConnectionClosedError,
            websockets.exceptions.ConnectionClosedOK,
            websockets.exceptions.InvalidURI,
        ) as e:
            logging.error(f"WS connection error: {e}")
        finally:
            if state.session_state.get("ws_connected"):
                state.session_state["ws_connected"] = False
                alarm_mgr.set_alarm(
                    AlarmId.REMOTE_CONTROL_CONNECTION_LOSS,
                    message="WS connection closed",
                )
            await asyncio.sleep(RETRY_INTERVAL)


def load_ru_provisioning(arg_parser, args):
    """Validate the provisioning flags and load the profile, or exit through arg_parser.error.

    A malformed profile is a startup error, not something to rediscover on
    every connect cycle; returns the validated dict, or None without
    --ru_provision_config.
    """
    if not args.ru_provision_config:
        return None
    if not args.ru_supervise:
        arg_parser.error("--ru_provision_config requires --ru_supervise (provisioning runs on the M-plane session)")
    if args.ru_forward:
        arg_parser.error("--ru_provision_config cannot be combined with --ru_forward (two writers of the O-RU config)")
    if args.ru_sync_timeout < 0:
        arg_parser.error("--ru_sync_timeout must be >= 0 seconds (0 reads the sync state once and never waits)")
    if args.ru_interface_timeout < 0:
        arg_parser.error("--ru_interface_timeout must be >= 0 seconds (0 reads the interfaces once and never waits)")
    if args.ru_config_wait_timeout < 0:
        arg_parser.error("--ru_config_wait_timeout must be >= 0 seconds (0 never waits)")
    config = None
    try:
        config = load_provision_config(args.ru_provision_config, yaml.safe_load)
    except (OSError, TypeError, ValueError, yaml.YAMLError) as err:
        arg_parser.error(f"--ru_provision_config: {err}")
    return config


async def orchestrator(args, alarm_mgr, ves_messages):  # pylint: disable=too-many-locals
    """Orchestrator: run NETCONF + WebSocket tasks."""
    # Create shared state
    state = AppState(profile=args.profile)
    ru_forwarder = RuForwarder(state, args, alarm_mgr, RETRY_INTERVAL) if args.ru_forward else None
    mplane_session = MplaneSession(state, args, alarm_mgr, RETRY_INTERVAL) if args.ru_supervise else None
    pm_files = PmFiles(state, ves_messages, args.pm_dir, args.pm_sftp_url, args.profile) if args.pm_sftp_url else None
    metrics_monitor = MetricsMonitor(
        alarm_mgr,
        MetricsThresholds(
            raise_consecutive=args.metrics_raise_consecutive,
            clear_consecutive=args.metrics_clear_consecutive,
            cpu_cores=args.metrics_cpu_cores or float(os.cpu_count() or 1),
            cpu_major_percent=args.metrics_cpu_major,
            cpu_critical_percent=args.metrics_cpu_critical,
            mem_major_percent=args.metrics_mem_major,
            mem_critical_percent=args.metrics_mem_critical,
            max_nof_ues=args.metrics_max_nof_ues,
            ue_major_percent=args.metrics_ue_major,
            rrc_fail_percent=args.metrics_rrc_fail_percent,
            rrc_min_attempts=args.metrics_rrc_min_attempts,
            pdu_fail_percent=args.metrics_pdu_fail_percent,
            pdu_min_attempts=args.metrics_pdu_min_attempts,
            l2_max_slot_percent=args.metrics_l2_max_slot_percent,
            fh_late_percent=args.metrics_fh_late_percent,
        ),
    )
    interface_versions = InterfaceVersions(alarm_mgr)
    pm_metrics = PmMetrics(state, args.profile, pm_files, metrics_monitor, alarm_mgr, interface_versions)
    if mplane_session:
        # registered first: start-up step 16 retrieves the O-RU information
        # before the O-RU is configured (O-RAN WG4 M-plane specification, Figure 6.1-1)
        mplane_session.register_cycle_handler(record_ru_info(state))
        if args.ru_provision:
            # registered next: the base configuration must exist before anything
            # else that registers on the cycle seam touches the O-RU
            provisioner = RuProvisioner(
                args.ru_provision,
                sync_timeout_s=args.ru_sync_timeout,
                interface_timeout_s=args.ru_interface_timeout,
                config_wait_timeout_s=args.ru_config_wait_timeout,
                app_state=state,
            )
            mplane_session.register_cycle_handler(provisioner.provision)
        # after the provisioner on the cycle seam: reconcile reads the
        # active-alarm-list of a configured O-RU
        ru_fault_bridge = RuFaultBridge(alarm_mgr)
        mplane_session.register_notification_handler(ru_fault_bridge.handle_notification)
        mplane_session.register_cycle_handler(ru_fault_bridge.reconcile)
        # measurement-result-stats stream whenever the O-RU sends them; --ru_pm
        # also writes the measurement objects on the cycle seam, after the
        # provisioner, from the profile's optional `pm` section (the adapter's
        # default set when absent)
        pm_config = (args.ru_provision or {}).get("pm")
        if pm_config and not args.ru_pm:
            logging.info("The provision profile's pm section is not applied without --ru_pm")
        ru_pm_bridge = RuPmBridge(pm_metrics, pm_config=pm_config, configure=args.ru_pm)
        mplane_session.register_notification_handler(ru_pm_bridge.handle_notification)
        mplane_session.register_cycle_handler(ru_pm_bridge.on_cycle)

    configure_app(state, args.autoheal, ru_supervised=args.ru_supervise, ru_provisioning=bool(args.ru_provision))

    # Skip the DU-facing loops (NETCONF session toward the DU, PM websocket)
    # when managing an O-RU — see mplane_session.du_facing_loops_enabled.
    # pm_metrics.run_pusher is an independent queue consumer and stays.
    run_netconf_main, run_ws_handler = du_facing_loops_enabled(args.profile, ru_forwarder is not None)
    if mplane_session and args.ru_provision and run_netconf_main:
        # The first NETCONF config decides whether the carriers stay down for energy saving
        # (ConfigManager.write_full_config); provisioning waits for it.
        state.ru_carriers_held = None

    await asyncio.gather(
        (
            netconf_main(state, args, alarm_mgr, ru_forwarder, ves_messages, mplane_session)
            if run_netconf_main
            else asyncio.sleep(0)
        ),
        ru_forwarder.run() if ru_forwarder else asyncio.sleep(0),
        mplane_session.run() if mplane_session else asyncio.sleep(0),
        (
            ws_handler(state, args, alarm_mgr, pm_metrics, interface_versions, ves_messages)
            if run_ws_handler
            else asyncio.sleep(0)
        ),
        pm_metrics.run_pusher(),
        pm_files.run() if pm_files else asyncio.sleep(0),
        ptp_log_monitor(args.ptp_log, state.ptp_stats_queue) if args.ptp_log else asyncio.sleep(0),
        (
            ptp_health_checker_consumer(
                state.ptp_stats_queue,
                args.ptp_max_latency,
                args.ptp_max_consecutive,
                args.ptp_master_clear_consecutive,
                alarm_mgr,
            )
            if args.ptp_log
            else asyncio.sleep(0)
        ),
    )


def start_flask(port=5000):
    """Run Flask in a background thread."""
    app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OCUDU O1 adapter.")

    parser.add_argument(
        "--netconf_host",
        type=str,
        default="localhost",
        help="The device IP or DN",
    )
    parser.add_argument(
        "--netconf_port",
        type=int,
        default=830,
        help="Specify this if you want a non-default port",
    )
    parser.add_argument(
        "--netconf_username",
        type=str,
        default="root",
        help="SSH user",
    )
    parser.add_argument(
        "--netconf_password",
        type=str,
        default="root",
        help="SSH pass",
    )
    parser.add_argument(
        "--netconf_password_file",
        type=str,
        default=None,
        help="File holding the SSH pass (instead of --netconf_password, which shows on the process command line)",
    )
    parser.add_argument(
        "--netconf_tls",
        action="store_true",
        help="Connect to the NETCONF server over TLS (RFC 7589) instead of SSH",
    )
    parser.add_argument(
        "--netconf_tls_port",
        type=int,
        default=6513,
        help="NETCONF-over-TLS port",
    )
    parser.add_argument(
        "--netconf_tls_cert_dir",
        type=str,
        default="/etc/netconf-tls-client",
        help="Directory holding client.crt, client.key and ca.crt for NETCONF-over-TLS",
    )
    parser.add_argument(
        "--ru_forward",
        action="store_true",
        help="Forward source NETCONF config updates to RU NETCONF server",
    )
    parser.add_argument(
        "--ru_netconf_host",
        type=str,
        default="10.10.0.192",
        help="RU NETCONF host IP Address",
    )
    parser.add_argument(
        "--ru_netconf_port",
        type=int,
        default=830,
        help="RU NETCONF port",
    )
    parser.add_argument(
        "--ru_netconf_username",
        type=str,
        default="",
        help="RU NETCONF username",
    )
    parser.add_argument(
        "--ru_netconf_password",
        type=str,
        default="",
        help="RU NETCONF password",
    )
    parser.add_argument(
        "--ru_netconf_password_file",
        type=str,
        default=None,
        help="File holding the RU NETCONF password (instead of --ru_netconf_password)",
    )
    parser.add_argument(
        "--ru_datastore",
        type=str,
        default="running",
        help="RU datastore to read the configuration from; edits go to candidate when the RU supports it, else running",
    )
    parser.add_argument(
        "--ru_supervise",
        action="store_true",
        help="Maintain a persistent supervised M-plane session to the RU NETCONF server",
    )
    parser.add_argument(
        "--ru_callhome",
        action="store_true",
        help="Accept the RU's NETCONF call-home (RFC 8071) instead of connecting out — "
        "for O-RUs that accept no inbound connections; requires the RU to advertise :interleave",
    )
    parser.add_argument(
        "--ru_callhome_port",
        type=int,
        default=4334,
        help="TCP port to listen on for the RU's call-home",
    )
    parser.add_argument(
        "--ru_callhome_bind",
        type=str,
        default="0.0.0.0",
        help="Address to bind the call-home listener",
    )
    parser.add_argument(
        "--ru_supervision_interval",
        type=int,
        default=60,
        help="o-ran-supervision notification interval in seconds",
    )
    parser.add_argument(
        "--ru_supervision_guard",
        type=int,
        default=10,
        help="o-ran-supervision guard timer overhead in seconds",
    )
    parser.add_argument(
        "--ru_provision_config",
        type=str,
        default=None,
        help="Full-config YAML (interface, processing, endpoint, carrier; optional tdd, activation, pm) applied to "
        "the RU on every connect cycle of the M-plane session",
    )
    parser.add_argument(
        "--ru_sync_timeout",
        type=int,
        default=300,
        help="Seconds to wait for the RU's sync-state LOCKED before leaving the carriers inactive (0 = read once)",
    )
    parser.add_argument(
        "--ru_interface_timeout",
        type=int,
        default=300,
        help=(
            "Seconds to wait, as hybrid-odu, for the management plane's VLAN interface before deferring "
            "provisioning to the next connect cycle (0 = read once)"
        ),
    )
    parser.add_argument(
        "--ru_config_wait_timeout",
        type=int,
        default=60,
        help=(
            "Seconds the first provisioning after start waits for the NETCONF config, which says whether the "
            "carriers stay down for energy saving, before provisioning without it (0 = never wait)"
        ),
    )
    # the validated profile dict, attached after parsing (load_ru_provisioning)
    parser.set_defaults(ru_provision=None)
    parser.add_argument(
        "--ru_role",
        choices=ROLES,
        default=None,
        help="NACM account group the M-plane session acts as (O-RAN WG4 M-plane specification, Table 6.5-1): "
        "sudo (default) or hybrid-odu; writes the role may not perform are skipped",
    )
    parser.add_argument(
        "--ru_pm",
        action="store_true",
        help="configure and activate the O-RU's o-ran-performance-management measurement objects on every "
        "connect cycle (requires --ru_supervise; measurement-result-stats are streamed regardless)",
    )
    add_rpc_log_argument(parser)
    add_peer_verification_arguments(parser)

    parser.add_argument(
        "--datastore",
        type=str,
        default="running",
        help="Datastore to use",
    )
    parser.add_argument(
        "--profile",
        choices=("gnb", "cu", "cucp", "cuup", "du", "ru"),
        default="gnb",
        help=(
            "NETCONF YANG profile served by the upstream server. Selects the "
            "default template (<profile>.yaml) and, for 'ru', skips yaml "
            "rendering entirely (raw config is just forwarded downstream)."
        ),
    )
    parser.add_argument(
        "-t",
        "--template",
        type=str,
        default=None,
        help="Config template filename (default: <profile>.yaml)",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=str,
        default="/tmp/config.yaml",
        help="Config filename",
    )
    parser.add_argument(
        "--http_port",
        type=int,
        default=5000,
        help="TCP port of the adapter's HTTP endpoints (/status, /config-healthy, /ru/status, ...)",
    )
    parser.add_argument(
        "-a",
        "--autoheal",
        action="store_true",
        help="Whether to reset health after one health check",
    )
    # WS parameters
    parser.add_argument(
        "--ws_host",
        type=str,
        default="localhost",
        help="WebSocket host",
    )
    parser.add_argument(
        "--ws_port",
        type=int,
        default=8001,
        help="WebSocket port",
    )

    # VES parameters
    parser.add_argument(
        "--ves_host",
        type=str,
        default="localhost",
        help="VES host",
    )
    parser.add_argument(
        "--ves_port",
        type=int,
        default=8443,
        help="VES port",
    )
    parser.add_argument(
        "--ves_username",
        type=str,
        default=None,
        help="VES username (required)",
    )
    parser.add_argument(
        "--ves_password",
        type=str,
        default=None,
        help="VES password (required, or --ves_password_file)",
    )
    parser.add_argument(
        "--ves_password_file",
        type=str,
        default=None,
        help="File holding the VES password (instead of --ves_password)",
    )
    parser.add_argument(
        "--ves_scheme",
        type=str,
        default="https",
        choices=["http", "https"],
        help="VES connection scheme (http or https)",
    )
    parser.add_argument(
        "--oam_ipv4_address",
        type=str,
        default="11.22.33.44",
        help="OAM IPv4 address",
    )
    parser.add_argument("--oam_port", type=int, help="SSH port the registration announces (default: --netconf_port)")
    parser.add_argument(
        "--source_name",
        help="sourceName of the VES events; unique per adapter (default: the ManagedElement id)",
    )
    parser.add_argument(
        "-r",
        "--registration",
        action="store_true",
        help="Send PNF registration on startup, or on the first config read without --source_name",
    )

    # File-based PM reporting
    parser.add_argument(
        "--pm_dir",
        type=str,
        default="/pm",
        help="Directory for PM files, shared with the SFTP server",
    )
    parser.add_argument(
        "--pm_sftp_url",
        type=str,
        default="",
        help="SFTP URL of --pm_dir announced to the SMO, e.g. sftp://pm@host:22/pm (empty disables file PM)",
    )

    # PTP monitor
    parser.add_argument(
        "--ptp_log",
        type=str,
        default="",
        help="Path to ptp4l log file to monitor (disabled if empty)",
    )
    parser.add_argument("--ptp_max_latency", type=int, default=120, help="Max PTP latency (ns) before raising alarm")
    parser.add_argument(
        "--ptp_max_consecutive", type=int, default=3, help="Number of consecutive breaches before raising alarm"
    )
    parser.add_argument(
        "--ptp_master_clear_consecutive",
        type=int,
        default=3,
        help="Number of consecutive good samples before clearing master->local alarm",
    )

    # Alarms raised from the gNB WS metrics
    parser.add_argument(
        "--metrics_raise_consecutive",
        type=int,
        default=3,
        help="Number of consecutive breaching metric reports before raising a metrics alarm",
    )
    parser.add_argument(
        "--metrics_clear_consecutive",
        type=int,
        default=3,
        help="Number of consecutive clean metric reports before clearing a metrics alarm",
    )
    parser.add_argument(
        "--metrics_cpu_cores",
        type=float,
        default=0.0,
        help="CPUs the gNB may use, which alarm 3003 measures the CPU usage against: the size of its cpuset, "
        "or its CPU limit in k8s (0 = the CPUs of the adapter's host)",
    )
    parser.add_argument("--metrics_cpu_major", type=float, default=85.0, help="CPU usage (%%) raising alarm 3003 MAJOR")
    parser.add_argument(
        "--metrics_cpu_critical", type=float, default=95.0, help="CPU usage (%%) raising alarm 3003 CRITICAL"
    )
    parser.add_argument(
        "--metrics_mem_major", type=float, default=85.0, help="Memory usage (%%) raising alarm 3004 MAJOR"
    )
    parser.add_argument(
        "--metrics_mem_critical", type=float, default=95.0, help="Memory usage (%%) raising alarm 3004 CRITICAL"
    )
    parser.add_argument(
        "--metrics_max_nof_ues",
        type=int,
        default=8192,
        help="The CU-CP's UE limit (cu_cp.max_nof_ues) alarm 2005 is measured against (0 = disabled)",
    )
    parser.add_argument(
        "--metrics_ue_major",
        type=float,
        default=90.0,
        help="RRC connections, in %% of --metrics_max_nof_ues, raising alarm 2005 MAJOR (CRITICAL at 100%%)",
    )
    parser.add_argument(
        "--metrics_rrc_fail_percent",
        type=float,
        default=10.0,
        help="Failed RRC connection establishments, in %% of the attempted ones, raising alarm 2006",
    )
    parser.add_argument(
        "--metrics_rrc_min_attempts",
        type=int,
        default=10,
        help="RRC connection establishment attempts the failure ratio of alarm 2006 is judged over",
    )
    parser.add_argument(
        "--metrics_pdu_fail_percent",
        type=float,
        default=10.0,
        help="Failed PDU session setups, in %% of the requested ones, raising alarm 2008",
    )
    parser.add_argument(
        "--metrics_pdu_min_attempts",
        type=int,
        default=10,
        help="PDU session setup requests the failure ratio of alarm 2008 is judged over",
    )
    parser.add_argument(
        "--metrics_l2_max_slot_percent",
        type=float,
        default=100.0,
        help="MAC DL max slot processing latency, in %% of the slot duration, raising alarm 3006",
    )
    parser.add_argument(
        "--metrics_fh_late_percent",
        type=float,
        default=1.0,
        help="Late UL fronthaul packets, in %% of the received ones, raising alarm 3008",
    )

    # Logging configuration
    parser.add_argument(
        "--loglevel",
        choices=(
            "CRITICAL",
            "FATAL",
            "ERROR",
            "WARN",
            "WARNING",
            "INFO",
            "DEBUG",
            "NOTSET",
        ),
        default="INFO",
        help="Log level",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Do I really need to explain?",
    )

    cmd_args = parser.parse_args()

    if cmd_args.template is None:
        # ru profile doesn't render a yaml; ConfigManager won't read this.
        cmd_args.template = f"{cmd_args.profile}.yaml"

    read_password_files(parser, cmd_args)

    if not 1 <= cmd_args.http_port <= 65535:
        parser.error("--http_port must be 1..65535 (a TCP port)")

    if cmd_args.ru_forward or cmd_args.ru_supervise:
        missing_ru_args = []
        # the flag carries a default, so only an explicitly emptied host is
        # rejected — and not with call-home, where the O-RU dials in
        if not cmd_args.ru_netconf_host and not cmd_args.ru_callhome:
            missing_ru_args.append("--ru_netconf_host")
        if not cmd_args.ru_netconf_username:
            missing_ru_args.append("--ru_netconf_username")
        if not cmd_args.ru_netconf_password:
            missing_ru_args.append("--ru_netconf_password (or --ru_netconf_password_file)")
        if missing_ru_args:
            parser.error(
                "Missing required RU NETCONF arguments when --ru_forward/--ru_supervise is set: "
                + ", ".join(missing_ru_args)
            )
        # o-ran-supervision models both timers as uint16 seconds
        if not 1 <= cmd_args.ru_supervision_interval <= 65535 or not 0 <= cmd_args.ru_supervision_guard <= 65535:
            parser.error(
                "--ru_supervision_interval must be 1..65535 and --ru_supervision_guard 0..65535 "
                "(o-ran-supervision uint16 seconds)"
            )

    if cmd_args.ru_callhome:
        if not cmd_args.ru_supervise:
            parser.error("--ru_callhome requires --ru_supervise (the call-home listener is the M-plane session's)")
        if not 1 <= cmd_args.ru_callhome_port <= 65535:
            parser.error("--ru_callhome_port must be 1..65535 (a TCP port)")

    if cmd_args.ru_role is not None:
        if not cmd_args.ru_supervise:
            parser.error("--ru_role requires --ru_supervise (the role is the M-plane session's account group)")
        if cmd_args.ru_role != ROLE_SUDO and cmd_args.ru_forward:
            parser.error(
                f"--ru_role {cmd_args.ru_role} cannot be combined with --ru_forward (the forwarder writes as sudo)"
            )

    if cmd_args.ru_pm and not cmd_args.ru_supervise:
        parser.error("--ru_pm requires --ru_supervise (the measurement objects are written on the M-plane session)")
    if cmd_args.ru_pm and cmd_args.ru_forward:
        parser.error("--ru_pm cannot be combined with --ru_forward (two writers of the O-RU performance configuration)")

    cmd_args.ru_provision = load_ru_provisioning(parser, cmd_args)

    logging.basicConfig(
        format="%(asctime)s \x1b[32;20m[%(levelname)s]\x1b[0m %(message)s",
        level=cmd_args.loglevel,
    )
    logging.info("OCUDU O1 adapter")

    if cmd_args.rpc_log:
        enable_rpc_log(cmd_args.rpc_log)
        logging.info("Recording the NETCONF conversation to %s", cmd_args.rpc_log)
    else:
        # Reduce ncclient verbosity
        logger = logging.getLogger("ncclient")
        logger.setLevel(logging.WARNING)

    restrict_ssh_algorithms()

    setup_peer_verification(parser, cmd_args)

    if not cmd_args.ves_username or not cmd_args.ves_password:
        parser.error(
            "--ves_username and --ves_password (or --ves_password_file) are required: there is no default VES login"
        )
    if cmd_args.registration and cmd_args.oam_ipv4_address == parser.get_default("oam_ipv4_address"):
        parser.error("--registration needs --oam_ipv4_address, the address the SMO reaches the NETCONF server at")
    if cmd_args.registration and cmd_args.profile == "ru" and not cmd_args.source_name:
        parser.error("--registration with --profile ru needs --source_name: the ru profile reads no ManagedElement")
    ves = VesMessages(
        host=cmd_args.ves_host,
        port=cmd_args.ves_port,
        username=cmd_args.ves_username,
        password=cmd_args.ves_password,
        scheme=cmd_args.ves_scheme,
        oam_ipv4_address=cmd_args.oam_ipv4_address,
        oam_port=cmd_args.oam_port or cmd_args.netconf_port,
        source_name=cmd_args.source_name,
        verify=cmd_args.ves_verify,
        logging=logging,
    )
    if cmd_args.registration:
        ves.send_pnf_registration(cmd_args.netconf_username, cmd_args.netconf_password)

    # Simple stdout notifier
    def alarm_notifier(evt: AlarmEvent) -> None:
        """Simple alarm notifier that logs state changes and sends to VES."""
        logging.info(
            f"{'ACTIVE' if evt.became_active else 'CLEARED'} "
            f"{evt.old_severity.name} -> {evt.new_severity.name} "
            f"trend={evt.trend.name} msg={evt.message or '-'}"
        )

        ves.send_alarm_event(evt)

    alarms = AlarmManager(
        ALARM_DEFINITIONS,
        notifier=alarm_notifier,
    )

    # Let's go
    flask_thread = threading.Thread(target=start_flask, args=(cmd_args.http_port,), daemon=True)
    flask_thread.start()

    # As a container's PID 1 the kernel drops signals without a handler, so SIGTERM would be
    # ignored until the runtime's SIGKILL; stop on it the way Ctrl-C does.
    signal.signal(signal.SIGTERM, signal.default_int_handler)

    try:
        # Run NETCONF + WebSocket together
        asyncio.run(orchestrator(cmd_args, alarms, ves))
    except KeyboardInterrupt:
        logging.info("Exiting...")
