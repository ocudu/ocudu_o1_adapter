#!/usr/bin/python3

# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""
This module is a stand-alone application for configuring ORAN radio units over Mplane.

The RuConfig class it drives lives in ru_config, shared with the O1 adapter's --ru_forward path;
this module owns the command-line front end.

Usage:
    This module can be executed as a standalone script.
"""

import argparse
import json
import logging
import socket
import sys
import xml.etree.ElementTree as ET

from ncclient import manager
from ncclient.operations import rpc as rpc_ops
from ncclient.operations.errors import OperationError, TimeoutExpiredError
from ncclient.transport import errors as transport_errors

from ofh_config_builder import compute_frame_structure, compute_num_prb
from peer_verification import known_hosts_ssh_config
from rpc_log import add_rpc_log_argument, enable_rpc_log
from ru_config import PM_GROUP_PREFIXES, ROLE_SUDO, ROLES, RuConfig
from ru_pm_bridge import parse_measurement_stats, requested_pm_config, SKIP
from ssh_algorithms import restrict_ssh_algorithms

RU_SSH_CONFIG = "/tmp/ru_controller_ssh_config"


def supervise(ru_config, interval, guard, max_notifications=None, print_pm=False):
    """Keep an O-RU supervision session alive, driven by notifications.

    Subscribes on ru_config.supervision_manager — the session the watchdog reset
    is dispatched on, since o-ran-supervision timers are per NETCONF session —
    and resets the O-RU watchdog each time a supervision-notification arrives,
    never on a fixed timer (a timer based reset would mask a genuine O-RU
    failure). No initial reset is sent: this loop keeps the react-only policy,
    where the O-RU supervises with its default timers and notifies on its own.
    A resident supervising session differs here and sends one reset right after
    subscribing, because the O-RU's supervision budget starts when it enters
    supervised mode on subscription; that policy belongs to such a session, not
    to this one-shot loop. When the O-RU keeps its own timers it says so in the
    reply's error-message, logged at WARNING. Blocks for the process lifetime; a
    transport failure or rpc-error is logged and re-raised for the caller to
    exit on.

    max_notifications: stop after handling this many supervision-notifications
    (None = run until the session fails). Intended for tests and bounded runs.
    print_pm: print each measurement-result-stats notification to stdout as
    "<metric> <value>" lines (ru_pm_bridge naming). It rides on this loop
    because subscribing puts the O-RU in supervised mode, so the watchdog
    must be fed while measurements are watched.
    """
    if ru_config.dry_run:
        logging.info("Dry run: skipping supervision loop")
        return
    supervision_tag = "{urn:o-ran:supervision:1.0}supervision-notification"
    timeout = interval + guard
    handled = 0
    supervision_session = ru_config.supervision_manager
    try:
        supervision_session.create_subscription()
        logging.info("Supervision started; waiting for supervision-notifications")
        while True:
            notification = supervision_session.take_notification(block=True, timeout=timeout)
            if notification is None:
                logging.warning("No supervision-notification within %ss; O-RU may be unresponsive", timeout)
                continue
            if ET.fromstring(notification.notification_xml).find(".//" + supervision_tag) is None:
                samples = parse_measurement_stats(notification.notification_xml) if print_pm else []
                for sample in samples:
                    print(f"{sample['name']} {sample['value']}", flush=True)
                if not samples:
                    logging.debug("Ignoring non-supervision notification")
                continue
            logging.info("supervision-notification received; resetting watchdog")
            reply = ru_config.reset_supervision_watchdog(interval, guard)
            if reply.get("error_message"):
                logging.warning("O-RU adjusted the supervision timers: %s", reply["error_message"])
            handled += 1
            if max_notifications is not None and handled >= max_notifications:
                logging.info("Supervision stopping after %d notification(s)", handled)
                return
    except (transport_errors.TransportError, rpc_ops.RPCError) as err:
        logging.error("Supervision failed: %s", err)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OCUDU O-RU controller.")

    # Netconf configs
    parser.add_argument("--host", type=str, default="localhost", help="The device IP or DN")
    parser.add_argument("-u", "--username", type=str, default="root", help="SSH user")
    parser.add_argument("-p", "--password", type=str, default="M1!T1!mt", help="SSH pass")
    parser.add_argument("--port", type=int, default=830, help="Specify this if you want a non-default port")
    parser.add_argument(
        "--callhome",
        action="store_true",
        help="Wait for an inbound NETCONF call-home (RFC 8071) instead of connecting out",
    )
    parser.add_argument("--callhome-port", type=int, default=4334, help="TCP port to listen on for call-home")
    parser.add_argument("--callhome-bind", type=str, default="0.0.0.0", help="Address to bind the call-home listener")
    parser.add_argument(
        "--known-hosts",
        type=str,
        default=None,
        help="known_hosts file carrying the RU's SSH host key (default: ~/.ssh/known_hosts)",
    )
    parser.add_argument("--no-hostkey-verify", action="store_true", help="Accept any RU SSH host key (lab use only)")
    parser.add_argument(
        "-d",
        "--datastore",
        type=str,
        default="running",
        help="Datastore to read the configuration from; edits go to candidate when the RU supports it, else running",
    )
    parser.add_argument(
        "--role",
        choices=ROLES,
        default=ROLE_SUDO,
        help="NACM account group to act as (O-RAN WG4 M-plane specification, Table 6.5-1); "
        "writes the role may not perform are skipped",
    )
    parser.add_argument("--get_config", action="store_true", help="Get current RU config")
    parser.add_argument(
        "--get_alarms", action="store_true", help="Get the RU's active o-ran-fm alarms, one JSON line per alarm"
    )
    parser.add_argument(
        "--prach_endpoint_names",
        type=str,
        default=None,
        help="Comma-separated names of the O-RU's PRACH rx endpoints, used to classify "
        "endpoints when deriving the DU config (--get_config) — needed for O-RUs whose "
        "endpoint names do not reveal PRACH",
    )
    parser.add_argument("--set_full_config", action="store_true", help="Set full RU config")
    parser.add_argument(
        "--set_pm",
        action="store_true",
        help="Activate the RU's performance measurements: every measurement object it advertises in "
        "measurement-capabilitites (the rx-window defaults when it advertises none)",
    )
    parser.add_argument(
        "--get_pm",
        action="store_true",
        help="Print the RU's measurement-result-stats as '<metric> <value>' lines until interrupted "
        "(implies --supervise; pair with --set_pm to start the measurements)",
    )
    parser.add_argument(
        "--pm-interval",
        type=int,
        default=60,
        help="--set_pm measurement and notification interval in seconds (one value for every group, so the "
        "O-RU never batches intervals into the multiple-* lists --get_pm does not print)",
    )

    # IETF interface config
    parser.add_argument("--set_interface", action="store_true", help="Set IETF interface config")
    parser.add_argument("--ru_mac_addr", type=str, default="aa:bb:cc:dd:ee:ff", help="RU MAC address")
    parser.add_argument("--vlan", type=int, default=127, help="C and U plane VLAN")

    # Processing elements
    parser.add_argument("--set_proc_elem", action="store_true", help="Set ORAN processing elements")
    parser.add_argument("--du_mac_addr", type=str, default="00:11:22:33:44:55", help="DU MAC address")

    # Endpoint configuration
    parser.add_argument("--set_endpoints", action="store_true", help="Set ORAN Uplane Tx/Rx endpoints")
    parser.add_argument("--iq_bitwidth", type=int, default=9, help="BFP compression bit width")
    parser.add_argument("--compression_type", type=str, default="STATIC", help="Compression type")
    parser.add_argument(
        "--rf_bandwidth_hz", type=int, default=100000000, help="Channel bandwidth in Hz (for DL and UL)"
    )
    parser.add_argument("--scs_khz", type=int, default=30, help="Subcarrier spacing in kHz")
    parser.add_argument(
        "--frame_structure", type=int, default=None, help="frameStructure; omitted -> smallest FFT covering the PRBs"
    )
    parser.add_argument("--prach_frame_structure", type=int, default=None, help="PRACH frameStructure; omitted -> 129")
    parser.add_argument("--prach_num_prb", type=int, default=None, help="PRACH endpoint PRBs; omitted -> 12")

    # Carrier configuration
    parser.add_argument("--set_carriers", action="store_true", help="Configure RF carriers")
    parser.add_argument("--dl_arfcn", type=int, default=640000, help="DL ARFCN")
    parser.add_argument("--dl_freq", type=int, default=3600000000, help="DL frequency in Hz")
    parser.add_argument("--tx_gain", type=float, default=27.0, help="Tx gain")
    parser.add_argument("--ul_arfcn", type=int, default=640000, help="DL ARFCN")
    parser.add_argument("--ul_freq", type=int, default=3600000000, help="UL frequency in Hz")
    parser.add_argument(
        "--n_ta_offset",
        type=int,
        default=None,
        help="rx-array-carriers n-ta-offset in Tc (TS 38.133 Table 7.1.2-2); omitted -> 25600 (FR1 FDD, and FR1 TDD "
        "without LTE-NR coexistence); 0 for FR1 FDD with LTE-NR coexistence, 39936 for FR1 TDD with LTE-NR "
        "coexistence, 13792 for FR2",
    )

    parser.add_argument(
        "--bind_tdd_pattern",
        action="store_true",
        help="After uploading the TDD pattern, bind the Tx/Rx array carriers to it (configurable-tdd-pattern). "
        "Off by default: some O-RU firmware hangs its NETCONF server on that edit and governs TDD device-side",
    )

    # Carrier activation
    parser.add_argument("--activate_carriers", action="store_true", help="Whether to apply Tx/Rx carriers are active")
    parser.add_argument(
        "--carrier_state",
        choices=["ACTIVE", "SLEEP", "INACTIVE"],
        default="ACTIVE",
        help="State to set the Tx/Rx carriers to; SLEEP needs ACTIVE carriers",
    )

    # Supervision watchdog keep-alive
    parser.add_argument(
        "--supervise",
        action="store_true",
        help="Keep the O-RU supervision session alive by resetting its watchdog on each supervision-notification",
    )
    parser.add_argument(
        "--supervision-interval", type=int, default=60, help="supervision-notification-interval in seconds"
    )
    parser.add_argument("--supervision-guard", type=int, default=10, help="guard-timer-overhead in seconds")
    parser.add_argument(
        "--wait-sync-locked",
        type=int,
        default=0,
        metavar="SECONDS",
        help="Wait up to SECONDS for the O-RU to report sync-state LOCKED before activating carriers (0 = no wait)",
    )
    parser.add_argument(
        "--wait-carriers-ready",
        type=int,
        default=0,
        metavar="SECONDS",
        help="After activation, poll up to SECONDS for every array-carrier to report READY and log the result "
        "as the activation receipt (carrier state is asynchronous; 0 = no readback)",
    )

    # Fronthaul transport delay bounds (microseconds), used to derive the DU
    # t1a/ta4 timing windows from the O-RU's o-ran-delay-management profile
    parser.add_argument("--t12-min", type=int, default=0, help="Min DU->RU transport delay in microseconds")
    parser.add_argument("--t12-max", type=int, default=0, help="Max DU->RU transport delay in microseconds")
    parser.add_argument("--t34-min", type=int, default=0, help="Min RU->DU transport delay in microseconds")
    parser.add_argument("--t34-max", type=int, default=0, help="Max RU->DU transport delay in microseconds")

    # Misc arguments
    parser.add_argument("--dry-run", action="store_true", help="Just print config but don't apply")
    parser.add_argument(
        "--log-level",
        choices=("CRITICAL", "FATAL", "ERROR", "WARN", "WARNING", "INFO", "DEBUG", "NOTSET"),
        default="INFO",
        help="Log level",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Do I really need to explain?")
    add_rpc_log_argument(parser)

    args = parser.parse_args()

    logging.basicConfig(format="%(asctime)s \x1b[32;20m[%(levelname)s]\x1b[0m %(message)s", level=args.log_level)
    logging.info("OCUDU mplane controller")

    if args.rpc_log:
        enable_rpc_log(args.rpc_log)
        logging.info("Recording the NETCONF conversation to %s", args.rpc_log)
    else:
        # Reduce ncclient verbosity
        logger = logging.getLogger("ncclient")
        logger.setLevel(logging.WARNING)

    restrict_ssh_algorithms()

    session = None  # pylint: disable=invalid-name,duplicate-code
    if not args.dry_run:
        ssh_config = None  # pylint: disable=invalid-name
        if args.no_hostkey_verify:
            logging.warning("NOT verifying the RU host key (--no-hostkey-verify)")
        elif args.known_hosts:
            try:
                ssh_config = known_hosts_ssh_config(args.known_hosts, RU_SSH_CONFIG)  # pylint: disable=invalid-name
            except ValueError as e:
                parser.error(f"--known-hosts {e}")
        ru_host = args.host  # pylint: disable=invalid-name
        # Let's go
        try:
            if args.callhome:
                logging.info("Waiting for NETCONF call-home on %s:%d", args.callhome_bind, args.callhome_port)
                # Accepted here rather than by manager.call_home(), which hands the bind address on as
                # the host, so known_hosts would be searched for 0.0.0.0 instead of the RU. create_server
                # sets SO_REUSEADDR, which call_home() does not (ncclient issue #578).
                with socket.create_server((args.callhome_bind, args.callhome_port)) as listener:
                    client_socket, _ = listener.accept()
                ru_host = client_socket.getpeername()[0]
                logging.info("Call-home connection from %s", ru_host)
                session = manager.connect_ssh(
                    host=ru_host,
                    sock=client_socket,
                    username=args.username,
                    password=args.password,
                    hostkey_verify=not args.no_hostkey_verify,
                    ssh_config=ssh_config,
                    look_for_keys=False,
                    allow_agent=False,
                )
            else:
                session = manager.connect(
                    host=args.host,
                    port=args.port,
                    username=args.username,
                    password=args.password,
                    hostkey_verify=not args.no_hostkey_verify,
                    ssh_config=ssh_config,
                    look_for_keys=False,
                    allow_agent=False,
                )  # pylint: enable=duplicate-code
            logging.info("Connected to %s as %s", ru_host, args.username)
        except transport_errors.AuthenticationError as e:
            logging.error("Authentication failed for user '%s': %s", args.username, e)
            sys.exit(1)
        except transport_errors.SSHUnknownHostError as e:
            logging.error(
                "Unknown host key for %s — add it to --known-hosts or pass --no-hostkey-verify: %s", ru_host, e
            )
            sys.exit(1)
        except transport_errors.SessionCloseError as e:
            logging.error("Session closed unexpectedly while connecting to RU: %s", e)
            sys.exit(1)
        except transport_errors.SSHError as e:
            logging.error("SSH error while connecting to %s: %s", ru_host, e)
            sys.exit(1)
        except (ConnectionError, TimeoutError) as e:
            logging.error("Couldn't connect to sysrepo on RU: %s", e)
            sys.exit(1)

    try:
        # inside the try so a template or rendering failure still closes the session
        ru_controller = RuConfig(session, args.datastore, role=args.role)

        if args.get_config:
            endpoint_config = None  # pylint: disable=invalid-name
            if args.prach_endpoint_names:
                endpoint_config = {
                    "prach_endpoints": [
                        {"name": name.strip()} for name in args.prach_endpoint_names.split(",") if name.strip()
                    ]
                }
            ru_controller.get_full_config(
                transport_delays_ns={
                    "t12_min_ns": args.t12_min * 1000,
                    "t12_max_ns": args.t12_max * 1000,
                    "t34_min_ns": args.t34_min * 1000,
                    "t34_max_ns": args.t34_max * 1000,
                },
                endpoint_config=endpoint_config,
            )

        if args.get_alarms:
            for active_alarm in ru_controller.get_active_alarms(strict=True):
                print(json.dumps(active_alarm))

        if args.set_pm:
            intervals = (f"{prefix}_interval" for prefix in PM_GROUP_PREFIXES)
            pm_config = dict.fromkeys((*intervals, "notification_interval"), args.pm_interval)
            pm_config = requested_pm_config(ru_controller, pm_config)
            if pm_config is not SKIP:
                logging.info("Active PM measurement objects: %s", ru_controller.configure_perf_measurement(pm_config))

        # Enable all base configs
        if args.set_full_config:
            args.set_interface = True
            args.set_proc_elem = True
            args.set_endpoints = True
            args.set_carriers = True
            args.activate_carriers = True

        if args.set_interface:
            ietf_interface_config = {"ru_mac_addr": args.ru_mac_addr, "vlan": args.vlan}
            ru_controller.set_ietf_interfaces(ietf_interface_config)

        if args.set_proc_elem:
            oran_processing_config = {
                "ru_mac_addr": args.ru_mac_addr,
                "du_mac_addr": args.du_mac_addr,
                "vlan": args.vlan,
            }
            ru_controller.set_oran_processing_elements(oran_processing_config)

        if args.set_endpoints:
            rf_bandwidth_mhz = int(args.rf_bandwidth_hz / 1e6)
            num_prb = compute_num_prb(rf_bandwidth_mhz, args.scs_khz)
            if num_prb is None:
                logging.error("Unsupported RF bandwidth: %s MHz at %s kHz SCS", rf_bandwidth_mhz, args.scs_khz)
                sys.exit(1)

            uplane_endpoint_config = {
                "iq_bitwidth": args.iq_bitwidth,
                "compression_type": args.compression_type,
                "num_prb": num_prb,
                "frame_structure": (
                    args.frame_structure
                    if args.frame_structure is not None
                    else compute_frame_structure(num_prb, args.scs_khz)
                ),
            }
            for key in ("prach_frame_structure", "prach_num_prb"):
                if getattr(args, key) is not None:
                    uplane_endpoint_config[key] = getattr(args, key)
            ru_controller.set_oran_uplane_tx_endpoints(uplane_endpoint_config)
            ru_controller.set_oran_uplane_rx_endpoints(uplane_endpoint_config)

        if args.set_carriers:
            uplane_carrier_config = {
                "dl_arfcn": args.dl_arfcn,
                "dl_freq": args.dl_freq,
                "ul_arfcn": args.ul_arfcn,
                "ul_freq": args.ul_freq,
                "tx_gain": args.tx_gain,
                "rf_bandwidth_hz": args.rf_bandwidth_hz,
            }
            if args.n_ta_offset is not None:
                uplane_carrier_config["n_ta_offset"] = args.n_ta_offset
            ru_controller.set_oran_uplane_tx_array_carriers(uplane_carrier_config)
            ru_controller.set_oran_uplane_rx_array_carriers(uplane_carrier_config)
            ru_controller.set_oran_uplane_low_level_tx_links()
            ru_controller.set_oran_uplane_low_level_rx_links()
            ru_controller.set_oran_uplane_tdd_7d1s2u_slot_6_4_4()
            if args.bind_tdd_pattern:
                ru_controller.bind_tdd_pattern_to_carriers()

        if args.activate_carriers:
            if (
                args.wait_sync_locked
                and args.carrier_state == "ACTIVE"
                and not args.dry_run
                and not ru_controller.wait_for_sync_locked(timeout_s=args.wait_sync_locked)
            ):
                logging.error("O-RU did not reach sync-state LOCKED; skipping carrier activation")
                sys.exit(1)
            if args.set_carriers or args.dry_run:
                # the default layout --set_carriers writes; a dry run cannot read the O-RU's carriers
                ru_controller.set_oran_uplane_carrier_active({"state": args.carrier_state})
            elif ru_controller.get_array_carriers(strict=True):
                ru_controller.set_array_carriers_active(args.carrier_state)
            else:
                logging.error("The O-RU has no array carriers; provision it first")
                sys.exit(1)
            if args.wait_carriers_ready and args.carrier_state == "ACTIVE" and not args.dry_run:
                receipt = ru_controller.wait_for_carriers_ready(timeout_s=args.wait_carriers_ready)
                summary = (  # pylint: disable=invalid-name
                    ", ".join(f"{name}={state}" for name, state in sorted(receipt.items())) or "none exposed"
                )
                if receipt and all(state == "READY" for state in receipt.values()):
                    logging.info("Carrier activation receipt: %s", summary)
                else:
                    logging.warning("Carriers not all READY (state is asynchronous): %s", summary)

        if args.supervise or args.get_pm:
            supervise(ru_controller, args.supervision_interval, args.supervision_guard, print_pm=args.get_pm)
    except (OperationError, TimeoutExpiredError, ConnectionError, TimeoutError, transport_errors.TransportError):
        # Already logged at the raise site; preserve the CLI exit code. ncclient's
        # OperationError covers RPCError; TimeoutExpiredError is its reply timeout.
        sys.exit(1)
    except KeyboardInterrupt:
        pass  # the way out of --supervise / --get_pm
    finally:
        if session is not None:
            try:
                session.close_session()
            except transport_errors.TransportError:
                pass
