# OCUDU O1 Adapter

## Overview

Python application acting as adapter between CU/DU towards the Service Management and Orchestration (SMO).
The application currently supports:
* Configuration Management (CM),
* Fault Management (FM).

Performance Managment (PM) is fed by the Json-based metrics service exposed over the Websocket interface of
OCUDU. Each `PerfMetricJob` reports either by `streamTarget` (JSON envelopes POSTed per metrics report) or by
`fileReportingPeriod`: gzipped TS 32.435 files in `--pm_dir`, announced by a VES `notifyFileReady` pointing at
`--pm_sftp_url`, from where the SMO downloads them. `fileLocation` is ignored.

In a Kubernetes deployment the O1-Adapter is supposed to be running as a sidecar container next to the e.g.
OCUDU DU container to control the config file generation/provisioning and livecycle of the Pod through a shared volume and REST-based API, respectively.

## Installation

Using `requirements.txt` or on Ubuntu with `sudo apt-get install python3-ncclient python3-flask python3-xmltodict python3-websockets python3-deepdiff`

Within a python virtual environment, install the requirements with `pip install -r requirements.txt`

## Operation

Upon start the application attempts to connect to a Config datastore over SSH/netconf. If it succeeds an initial configuration file will be genereated using the `running` datastore.

## Manual Execution

Make sure a Netconf server is running an can be reached over `localhost` on port `830` (those defaults can be changed over the command line). Run the app in one console:

`$ python3 src/o1_adapter`

The application will listen on all available network interfaces including `localhost`, on port 5000 (`--http_port` sets another, e.g. when two adapters share a host's network).

In another console use `curl` to check the config healthiness:

`$ curl -i http://localhost:5000/config-healthy`

It should report the config to be healthy.

A config change that OCUDU cannot apply at runtime makes the adapter write the new config file and then send
OCUDU the `quit` command over the remote-control WebSocket, so OCUDU exits and its supervisor (e.g. the kubelet)
starts it again with the new file. Until OCUDU has closed the WebSocket after `quit` (it does when it exits), the
change is pending and `/config-healthy` reports `Error code 400` config unhealthy. Without a WebSocket session (OCUDU
not running yet, or its remote control not answering) `quit` is sent as the first command of the next session. So a
liveness probe on `/config-healthy` restarts an OCUDU whose remote control stays unreachable or that does not exit on
`quit`. Give such a probe more time than OCUDU needs to start. While a restart is pending the adapter holds back the
next config change, for up to 60 seconds, so a change OCUDU can take at runtime reaches the restarted OCUDU. Where
the adapter sees OCUDU's processes (a pod with `shareProcessNamespace`), a session of an OCUDU that started after the
config file was last written gets no `quit`: it has read the file.

SIB2, SIB3 and SIB4 changes and mobility changes (report configurations, cells, neighbour relations) are applied to
the running OCUDU with the `sib_update` and `mobility_*` remote commands instead, without a restart; a change these
commands cannot make, or one OCUDU refuses or does not answer, falls back to the restart.

A cell of the CU-CP is locked and barred through its `NRCellCU`: `admin_state` (`unlocked` or `locked`) and
`cell_barred` in `ocudu_nrcellcu_extensions`. A change is applied to the running CU-CP without a restart: the
adapter reads the cell's state (`cell_status`) and sends only what differs (`cell_bar`, `cell_unbar`, `cell_lock`,
`cell_unlock`). It does so again on every new WebSocket session, and every 30 seconds for a cell that is not in
its state yet, for example because its DU has not connected. A cell that was sent a command is read once more
after those 30 seconds: the CU-CP answers before the DU has applied the change, and takes the change back if the
DU fails it. A cell whose `NRCellCU` loses the extension goes back to `unlocked` and not barred. A cell has one
lock and two reasons for it: it stays locked while its `admin_state` is `locked` or its `energySavingControl` is
`toBeEnergySaving`.

One edit may change several cells, or all of them. It may also change a cell's state together with a SIB or a
mobility setting and is still applied without a restart, with one exception: the edit that gives the first
`NRCellCU` its extension, or takes it from the last one. The config file gains or loses its list of cells then
(below), and with a SIB or mobility change in the same edit the adapter restarts OCUDU.

The adapter also writes the state into the config file as `cu_cp.logical_cells`, so a restarted CU-CP starts with
it. It does so once any `NRCellCU` carries the extension, and then for every `NRCellCU` (and, on a gNB, for the
cells of its DU): a CU-CP that is given this list activates only the cells in it. Keep an `NRCellCU` for every
cell of the CU-CP once one of them is locked or barred.

To reset the health status by hand send the following command to the server:

`$ curl -H 'Content-Type: application/json' -d '{ "restarted": True}' -X POST http://localhost:5000/restarted`

An example Docker and k8s integration is provided.

### Seeding the datastore from a gNB config

`src/yaml_to_netconf.py` turns an OCUDU YAML config into the initial NETCONF config of the matching netconf
profile (its `--custom-config`), over the netconf image's bundled config of that profile as a scaffold; the
profile follows from the scaffold. `--strict` renders the result back with the adapter's templates and fails
when that would run a different config than the YAML describes; `--residual` writes the keys the model has no
place for to a separate file, a partial config to merge into the config the adapter renders (maps by key, lists
by index):

```
$ docker run --rm --entrypoint cat <netconf image> /opt/dev/configs/config_gnb.xml > scaffold.xml
$ python3 src/yaml_to_netconf.py -i gnb.yaml -s scaffold.xml -o seed.xml --strict --residual residual.yaml
```

`src/render_config.py` is the other direction: it renders the YAML config the adapter would write for a
NETCONF config, offline.

With `--ru_supervise`, `GET /ru/status` reports the O-RU as the M-plane session
sees it and `GET /ru/ready` answers 200 only once the session is supervised and
the carriers are active (503 otherwise), for a probe of whatever must wait for
the O-RU; see [docs/mplane-service.md](docs/mplane-service.md).

### Passwords from files

A password on the command line can be read by every user of the host (`ps`,
`/proc/<pid>/cmdline`). Each password option has a `_file` form that reads it
from a file instead, such as a mounted Kubernetes Secret: `--netconf_password_file`,
`--ru_netconf_password_file` and `--ves_password_file`. Trailing line breaks are
not part of the password; giving both forms of one password, or a missing or
empty file, is a usage error at startup.

The VES collector login has no default: the adapter refuses to start without
`--ves_username` and `--ves_password` (or `--ves_password_file`).

### Verifying the peers

The adapter authenticates every peer by default and refuses to start when it has nothing to verify
against. Each check has an opt-out for lab setups, which is logged as a warning:

| Peer | Verified against | Opt-out |
|------|------------------|---------|
| NETCONF server, SSH | `--netconf_known_hosts` (default `/etc/netconf-ssh/known_hosts`) | `--netconf_no_hostkey_verify` |
| NETCONF server, TLS (`--netconf_tls`) | `ca.crt` in `--netconf_tls_cert_dir` | none |
| RU (`--ru_forward`, `--ru_supervise`) | `--ru_known_hosts` (default `/etc/ru-ssh/known_hosts`) | `--ru_no_hostkey_verify` |
| VES collector, `https` | `--ves_ca_file`, or the system CA store | `--ves_insecure` |

A `known_hosts` entry has to name the port whenever it is not 22:

```bash
printf '[%s]:%s %s\n' localhost 830 "$(cut -d' ' -f1,2 ./ssh_host_ed25519_key.pub)" > known_hosts
```

With `--ru_callhome` the RU connects in, so its entry is keyed by the address it calls from, either
bare or as `[<address>]:830`.

Provision the NETCONF server to match — see *Provision the SSH host key* in the `ocudu_netconf`
README, or `o1.netconfServer.ssh.hostKeySecret` under Helm — otherwise the key changes on every
netconf image rebuild. RSA host keys work: `known_hosts` records them as `ssh-rsa`, and the adapter
negotiates them as `rsa-sha2-512`/`rsa-sha2-256`.

`--netconf_hostkey_verify` is accepted for compatibility and ignored.

### Registering with an SMO

`--registration` sends one `pnfRegistration` event to the VES collector. The SMO
then mounts the NETCONF server at `--oam_ipv4_address` and `--oam_port` (default: `--netconf_port`)
with the NETCONF login, password included. Set both to the address the SMO reaches the server at
(`--registration` refuses to start without `--oam_ipv4_address`), which differs from the adapter's own when NAT or a Kubernetes NodePort sits in between. The
registration always announces NETCONF over SSH with the password login, also with `--netconf_tls`
(the TLS endpoint runs alongside SSH), so `--oam_port` is the SSH port, never the TLS one.

The SMO files the events under the mounted node by their `sourceName`. Without `--source_name`, the
registration, alarms and state changes are named after the ManagedElement id, like the PM and
`notifyMOIAttributeValueChanges` events: the registration waits for the first config read, and events
sent before it carry `ocududu`. If the ManagedElement id changes, the adapter registers again under
the new id. `--profile ru` reads no ManagedElement, so `--registration` there needs `--source_name`.

`--source_name` pins the name of the registration, alarms and state changes. Give each adapter
registering with the same SMO its own name, e.g. in a split where all components share one
ManagedElement id:

```
$ python3 src/o1_adapter.py --registration --oam_ipv4_address 192.0.2.10 --oam_port 30830 --source_name du1
```

The registration carries the gNB's version as `softwareVersion` and its build hash as `buildHash` in the
`additionalFields`, as the gNB's `version` remote command reports them. Until the gNB answers, or with a gNB older than
that command, `softwareVersion` is `unknown`. When they change, e.g. after a gNB upgrade, the adapter registers again.

### Interface versions

The adapter is written for given versions (MAJOR.MINOR) of the gNB's remote control and metrics interfaces, see
`interface_versions.h` in OCUDU and `SUPPORTED_VERSIONS` in `src/interface_versions.py`. On every Websocket connection
it reads the remote control version from the gNB's `version` command and the metrics version from its
`metrics_subscribe` response. A different major version, or an older minor version than the supported one, raises
alarm 1006 `INTERFACE_VERSION_MISMATCH` (MAJOR), e.g. after the gNB was upgraded without the adapter. A gNB older than
the versioning reports no version: the adapter logs a warning and raises no alarm.

The adapter sends its remote control version in the `version` field of the commands that carry parameters, so a gNB of
another major version rejects them instead of misreading them.

### Adapter component profiles

The adapter ships templates for the following gNB split components: `gnb.yaml`, `cu.yaml`, `cucp.yaml`, `cuup.yaml` and `du.yaml`. Select one with `--profile`, e.g.:

```
$ python3 src/o1_adapter.py --profile cucp
```

`--profile` defaults to `gnb` and selects `<profile>.yaml` as the rendering template. Pass `--template <file>` to override the template explicitly. The special value `--profile ru` skips YAML rendering entirely and only forwards the raw NETCONF config downstream.

### RU controller within O1 Adapter

With the option `--ru_forward` the O1 Adapter automatically forwards configuration updates from the NETCONF server of the DU to the NETCONF server of the RU. In this case it has to be ensured, that two NETCONF servers are reachable. One represents the NETCONF server on the DU and the other NETCONF server runs on the RU. Then the forwarding can be achieved by the following command:

```
$ python3 src/o1_adapter.py --netconf_host <DU-IP-ADDRESS> --netconf_username <DU-NETCONF-USERNAME> --netconf_password <DU-USER-PASSWORD> --netconf_known_hosts <DU-KNOWN-HOSTS> --ru_forward --ru_netconf_host <RU-IP-ADDRESS> --ru_netconf_username <RU-NETCONF-USERNAME> --ru_netconf_password <RU-USER-PASSWORD> --ru_known_hosts <RU-KNOWN-HOSTS>
```

### Metrics alarms

The adapter checks every metric report of the gNB's Websocket (`src/metrics_monitor.py`) for overload, capacity
and malfunction conditions and raises them as FM alarms towards the SMO:

| ID | Name | Raised on (metric report) | Severity |
|---|---|---|---|
| 2001 | `AMF_CONNECTION_LOSS` | `cu-cp.ngaps.ngap[].connected` is false (no debouncing) | MAJOR |
| 2005 | `UE_CAPACITY_NEAR_LIMIT` | peak RRC connections over all DUs ≥ `--metrics_ue_major` % of `--metrics_max_nof_ues` | MAJOR, CRITICAL at 100 % |
| 2006 | `RRC_ESTABLISHMENT_FAILURES` | per DU: failed RRC connection establishments (attempted − successful when the gNB does not report the failures) > `--metrics_rrc_fail_percent` % of the attempted ones, judged over at least `--metrics_rrc_min_attempts` attempts | MAJOR, CRITICAL when all failed |
| 2008 | `PDU_SESSION_SETUP_FAILURES` | per AMF: failed PDU session setups > `--metrics_pdu_fail_percent` % of the requested ones, judged over at least `--metrics_pdu_min_attempts` requests | MAJOR, CRITICAL when all failed |
| 3003 | `CPU_OVERLOAD` | `app_resource_usage.cpu_usage_percent` (in % of one core) divided by `--metrics_cpu_cores` ≥ `--metrics_cpu_major` / `--metrics_cpu_critical` | MAJOR / CRITICAL |
| 3004 | `MEMORY_OVERLOAD` | `app_resource_usage.mem_usage_percent` ≥ `--metrics_mem_major` / `--metrics_mem_critical` | MAJOR / CRITICAL |
| 3006 | `L2_REALTIME_DEADLINE_MISS` | per cell: FAPI error indications, late DL/UL HARQs, or MAC DL max slot latency > `--metrics_l2_max_slot_percent` % of the slot | CRITICAL on error indications, else MAJOR |
| 3008 | `FRONTHAUL_TIMING_VIOLATION` | per cell: late UL packets > `--metrics_fh_late_percent` %, any late DL slot or C/U-plane message; any symbol skipped by the OFH timing source | MAJOR |
| 3009 | `PRACH_RECEPTION_FAILURE` | per cell: any PRACH occasion closed without a PRACH packet received (e.g. a misconfigured VLAN or PRACH eAxC on the O-RU) | MAJOR |
| 3010 | `UL_RECEPTION_FAILURE` | per cell: any UL symbol whose reception window closed without its packet (e.g. a misconfigured VLAN or UL eAxC on the O-RU, or packets arriving too late) | MAJOR |
| 3011 | `RU_CARRIER_SWITCH_FAILURE` | with `--ru_supervise`: the O-RU carriers did not reach their state when every cell switched to energy saving (READY for SLEEP, DISABLED for INACTIVE) or back (READY); the switch is retried every 60 s, and the next successful one clears it | MAJOR |

An alarm is raised after `--metrics_raise_consecutive` breaching reports and cleared after
`--metrics_clear_consecutive` clean ones (3 each by default). Its severity changes alike: it escalates after
`--metrics_raise_consecutive` reports above it and de-escalates after `--metrics_clear_consecutive` reports below
it. Only a change of state or severity is sent northbound. The affected cells and the probable cause go in the alarm's `additionalInformation`.
The RRC and PDU session counters are cumulative in the gNB; the adapter works on their increase between reports.
An alarm only fires if the gNB reports its metrics: enable the scheduler, MAC, OFH, CU-CP and resource-usage
metric layers in the gNB's `metrics` configuration.

The gNB reports its CPU usage in % of one core, e.g. 400 % for four busy cores. Set `--metrics_cpu_cores` to the
CPUs the gNB may use: the size of its cpuset (`taskset`/`isolcpus`), or the CPU limit of its container in k8s.
By default the adapter assumes all CPUs of its own host, which fits a gNB on the same bare-metal host but makes
alarm 3003 fire late when the gNB is restricted to fewer cores.

## O-RU Mplane

The adapter includes an Mplane client for O-RAN WG4 O-RUs, in two layers:

* **Client / CLI**: the `RuConfig` library in `src/ru_config.py` (also
  driven by the `--ru_forward` path) and the stand-alone CLI in
  `src/ru_controller.py`. It provisions the fronthaul (interfaces,
  processing element, endpoints, carriers, links, TDD pattern and
  activation), derives the DU timing windows from the O-RU's
  delay-management data, discovers capabilities through the yang-library,
  keeps the supervision session alive, configures performance measurements
  and reads the synchronization state. `--role` selects the NACM account
  group the client acts as (`sudo`, the default, or `hybrid-odu` per the
  O-RAN WG4 M-plane specification, Table 6.5-1). See
  [docs/mplane-client.md](docs/mplane-client.md).
* **Service** (`--ru_supervise`): a resident supervised Mplane session owned
  by the adapter — reconnecting, notification-driven supervision for the
  process lifetime, optional call-home (`--ru_callhome`, RFC 8071),
  provision-on-connect from a YAML profile (`--ru_provision_config`, with
  carrier activation gated on the O-RU reporting sync LOCKED), the account
  role the session acts as (`--ru_role`), the O-RU's o-ran-fm faults mirrored
  into the alarm registry and VES (alarm ids 4000 + fault-id), the O-RU's
  performance measurements streamed through the PM pipeline (`--ru_pm`
  configures the measurement objects), and the session lifecycle surfaced in
  the shared state, the log and alarms 1003/1004. `--profile ru` runs it
  without the DU-facing loops. See
  [docs/mplane-service.md](docs/mplane-service.md).

Development and testing against a simulated O-RU is described in
[docs/mplane-sim-testing.md](docs/mplane-sim-testing.md). `--rpc_log FILE`
(CLI and adapter) records the raw NETCONF conversation.

## RU controller

The RU controller is a stand-alone application to configure an O-RU over Mplane.
It verifies the RU's SSH host key against `--known-hosts` (default `~/.ssh/known_hosts`); see
[Verifying the peers](#verifying-the-peers) for the entry format. `--no-hostkey-verify` accepts any key
(lab use only).
Taking an example RU that exposes it's Netconf interface over `10.10.0.100` using `admin/admin` as login credentials for example, we can retrieve the current RU config with:

```
$ ./ru_controller.py --host=10.10.0.100 -u admin -p admin --known-hosts ./known_hosts -d running --get_config
```

We can activate the carrier with:

```
$ ./ru_controller.py --host=10.10.0.100 -u admin -p admin --known-hosts ./known_hosts -d running --tx_gain=26.0 --activate_carriers --carrier_state ACTIVE
```

Run a full RU configuration with:

```
$ ./ru_controller.py --host=10.10.0.100 -u admin -p admin --known-hosts ./known_hosts -d running --set_full_config --ru_mac_addr=00:a0:0a:01:a4:42 --vlan=127 --du_mac_addr=9c:69:b4:66:cd:48 --iq_bitwidth=9  --compression_type=STATIC --rf_bandwidth_hz=100000000 --dl_arfcn=649980 --dl_freq=3749700000 --tx_gain=39 --ul_arfcn=649980 --ul_freq=3749700000 --carrier_state ACTIVE
```

Note: Full configuration has only been verified for a subset of configuration, e.g. with TDD 100MHz, PRACH format B4.

## License

This project is licensed under the BSD 3-Clause Open MPI variant License – see the [LICENSE](./LICENSE) file for details.
