# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""Authentication of the adapter's peers: the NETCONF server's and the RU's SSH host keys, and the
VES collector's TLS certificate. Each is verified unless its *_no_hostkey_verify / --ves_insecure
opt-out is set."""

import argparse
import logging
import os

from mplane_session import du_facing_loops_enabled

# ncclient reads ~/.ssh/known_hosts and takes another location only through an ssh_config, so each
# --*_known_hosts is passed to it in one written here. Fixed paths: rewritten every start.
NETCONF_SSH_CONFIG = "/tmp/netconf_ssh_config"
RU_SSH_CONFIG = "/tmp/ru_ssh_config"


def known_hosts_ssh_config(known_hosts: str, config_path: str) -> str:
    """Write an ssh_config at config_path that makes ncclient verify against known_hosts.

    manager.connect() takes no known_hosts path, only an ssh_config naming one. Returns
    config_path; raises ValueError when known_hosts cannot be read.
    """
    if not os.access(known_hosts, os.R_OK):
        raise ValueError(f"'{known_hosts}' is missing or unreadable")
    # paramiko expands the login name while it reads an ssh_config, and getpass fails for a uid
    # with no passwd entry, as under Kubernetes. LOGNAME comes first in its lookup.
    os.environ.setdefault("LOGNAME", "o1-adapter")
    with open(config_path, "w", encoding="utf-8") as ssh_config:
        ssh_config.write(f"Host *\n    UserKnownHostsFile {known_hosts}\n")
    return config_path


def add_peer_verification_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the host key and certificate verification flags on ``parser``."""
    parser.add_argument(
        "--netconf_known_hosts",
        type=str,
        default="/etc/netconf-ssh/known_hosts",
        help="known_hosts file carrying the NETCONF server's SSH host key",
    )
    parser.add_argument(
        "--netconf_no_hostkey_verify",
        action="store_true",
        help="Accept any NETCONF server SSH host key (lab use only)",
    )
    parser.add_argument(
        "--netconf_hostkey_verify",
        action="store_true",
        help="Deprecated and ignored: the host key is verified unless --netconf_no_hostkey_verify is set",
    )
    parser.add_argument(
        "--ru_known_hosts",
        type=str,
        default="/etc/ru-ssh/known_hosts",
        help="known_hosts file carrying the RU's SSH host key; with --ru_callhome, keyed by the RU's address",
    )
    parser.add_argument(
        "--ru_no_hostkey_verify",
        action="store_true",
        help="Accept any RU SSH host key (lab use only)",
    )
    parser.add_argument(
        "--ves_ca_file",
        type=str,
        default=None,
        help="CA bundle (PEM) that verifies the VES collector's certificate (default: the system CA store)",
    )
    parser.add_argument(
        "--ves_insecure",
        action="store_true",
        help="Accept any VES collector certificate (lab use only)",
    )


def setup_peer_verification(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Check the verification inputs and set what the connect sites read: netconf_hostkey_verify,
    netconf_ssh_config, ru_hostkey_verify, ru_ssh_config and ves_verify."""
    if args.netconf_hostkey_verify:
        logging.warning("--netconf_hostkey_verify is deprecated: the host key is verified by default")
    run_netconf_main, _ = du_facing_loops_enabled(args.profile, args.ru_forward)
    args.netconf_hostkey_verify, args.netconf_ssh_config = _ssh_verification(
        parser,
        used=run_netconf_main and not args.netconf_tls,  # TLS authenticates the server by its certificate
        opt_out=args.netconf_no_hostkey_verify,
        known_hosts=args.netconf_known_hosts,
        config_path=NETCONF_SSH_CONFIG,
        what="NETCONF server",
        flag="netconf",
    )
    args.ru_hostkey_verify, args.ru_ssh_config = _ssh_verification(
        parser,
        used=args.ru_forward or args.ru_supervise,
        opt_out=args.ru_no_hostkey_verify,
        known_hosts=args.ru_known_hosts,
        config_path=RU_SSH_CONFIG,
        what="RU",
        flag="ru",
    )

    if args.ves_ca_file and not os.access(args.ves_ca_file, os.R_OK):
        parser.error(f"--ves_ca_file '{args.ves_ca_file}' is missing or unreadable")
    if args.ves_insecure and args.ves_scheme == "https":
        logging.warning("NOT verifying the VES collector certificate (--ves_insecure)")
    args.ves_verify = False if args.ves_insecure else (args.ves_ca_file or True)


# pylint: disable-next=too-many-arguments
def _ssh_verification(parser, *, used, opt_out, known_hosts, config_path, what, flag):
    """(hostkey_verify, ssh_config) for one SSH peer."""
    if not used:
        return False, None
    if opt_out:
        logging.warning("NOT verifying the %s host key (--%s_no_hostkey_verify)", what, flag)
        return False, None
    try:
        ssh_config = known_hosts_ssh_config(known_hosts, config_path)
    except ValueError as e:
        parser.error(f"--{flag}_known_hosts {e} (or pass --{flag}_no_hostkey_verify)")
    logging.info("Verifying the %s host key against %s", what, known_hosts)
    return True, ssh_config
