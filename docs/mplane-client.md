<!--
SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
SPDX-License-Identifier: BSD-3-Clause-Open-MPI
-->

# O-RU Mplane client

The adapter's Mplane client for O-RAN WG4 O-RUs is split in two:
`src/ru_config.py` holds the `RuConfig` library class (also used by the
adapter's `--ru_forward` path), and `src/ru_controller.py` is the stand-alone
CLI for interactive bring-up and debugging. Everything it writes is validated
by the O-RU's own YANG schemas; everything it derives is computed from the
published O-RAN WG4 models and 3GPP tables.

## What it covers

| Area | Model | Support |
|---|---|---|
| Fronthaul provisioning | o-ran-uplane-conf, o-ran-processing-element, ietf/o-ran-interfaces | full write path: interfaces, processing element, endpoints, carriers, links, TDD, activation |
| Delay management | o-ran-delay-management | read + DU-side timing derivation |
| Capability discovery | o-ran-module-cap, ietf-yang-library | read (RFC 8525 with RFC 7895 modules-state fallback) |
| Supervision | o-ran-supervision | watchdog reset RPC + notification-driven supervise loop |
| Performance management | o-ran-performance-management | measurement-object configuration for the rx-window, transceiver, tx, epe, symbol-rssi, tssi, rssi, tx-antenna, tx-output-power, ethernet and pim groups (two-phase, each group in its own edit, `configure_perf_measurement`, CLI `--set_pm`); CLI `--get_pm` prints the `measurement-result-stats` results and the adapter's resident session streams them ([mplane-service.md](mplane-service.md)) |
| Synchronization | o-ran-sync | status read, sync-LOCKED wait; ptp-config write where the O-RU permits it |
| Fault management | o-ran-fm | active-alarm-list read (`get_active_alarms(strict=)`, CLI `--get_alarms`) and alarm-notif parsing (`fm_parsers`); the adapter's resident session consumes them |
| Not implemented | software/file management, user management, certificates, trace/troubleshooting, ALD, beamforming | out of scope — use vendor tooling or the O-RU's own procedures |

## Provisioning

`set_full_config()` applies a complete fronthaul configuration in the order
a validating O-RU requires (later objects hold YANG references to earlier
ones):

1. VLAN interface (`ietf-interfaces` + `o-ran-interfaces`)
2. processing element (its transport-flow must match the interface)
3. low-level TX/RX endpoints (compression, frame parameters, e-axcid)
4. TX/RX array carriers (`type NR`, `n-ta-offset`, RF parameters)
5. low-level links (which commit MAC/VLAN/CoS towards hardware)
6. TDD pattern upload **and per-carrier binding** — a configurable TDD
   pattern applies only to carriers referencing it via the
   `configurable-tdd-pattern` leafref, and pattern validation happens at
   carrier activation; both are skipped when the O-RU does not advertise
   `CONFIGURABLE-TDD-PATTERN-SUPPORTED`. On the CLI the binding is opt-in
   (`--bind_tdd_pattern`): `--set_carriers` uploads the pattern exactly as
   upstream did, because some O-RU firmware hangs its NETCONF server on the
   binding edit and governs TDD device-side; the config-driven
   `set_full_config` binds unless `tdd.carrier_binding: false`
7. carrier activation — all carriers in a single edit-config;
   `skip_activation=True` defers this step so callers can gate it on
   synchronization (`activate_full_config()` applies it later)

Every edit-config follows O-RAN WG4 M-plane specification clauses 9.1.5 and
9.1.6, so it does not collide with the SMO, which edits the same O-RU in a
hybrid deployment. The adapter locks running first. When the O-RU advertises
`:candidate`, it also locks candidate, edits candidate and commits it, and a
failed edit or commit discards the candidate changes. Locking running as well
follows RFC 6241, Appendix E.1.1: a commit fails with `in-use` while another
client holds running. Otherwise the adapter edits running, with
`rollback-on-error` when the O-RU advertises it. The locks are released in
reverse order in both cases. A `lock-denied` lock gets 5 attempts, 2 s apart.
When another client still holds the lock after them, provisioning and the
measurement configuration run again 30 s later in the same session, and
`/ru/status` reports `LOCK_DENIED` meanwhile.

The eAxC layout is data, not code: `dl_port_id` / `ul_port_id` /
`prach_port_id` lists select the eAxC assignment and drive endpoint, carrier,
link and activation entry counts (defaults preserve the legacy 4x4 layout;
PRACH keeps its deliberate crossed carrier pairing). Endpoint **names** are
data too — they are the O-RU's fixed device data, and not every vendor's
names fit prefix+index generation (zero-padded, non-consecutive,
type-blind) — so explicit `tx_endpoints` / `rx_endpoints` /
`prach_endpoints` lists (`[{name, eaxc_id}]`) take precedence over the
generated prefix+index names, and the same declarations drive rx-endpoint
classification on readback (which endpoint carries PRACH is an operator
assignment, not something names reliably reveal — `--prach_endpoint_names`
supplies it to `--get_config`). `n-ta-offset` defaults to 25600 Tc, the
3GPP TS 38.133 Table 7.1.2-2 value for FR1 FDD and for FR1 TDD without
LTE-NR coexistence; `--n_ta_offset` (config `carrier.n_ta_offset`) sets 0
for FR1 FDD with LTE-NR coexistence, 39936 for FR1 TDD with LTE-NR
coexistence or 13792 for FR2.

## Configuration dict

`set_full_config(config_dict)` takes one dict with six sections; the CLI
builds it from its options, library callers pass it directly:

- `interface`: `ru_mac_addr`, `vlan`, optional `base_interface` (the
  physical port the VLAN interface rides on; the template defaults it),
  optional `l2_mtu` (the port's L2 MTU written to the `o-ran-interfaces`
  augment, 64..65535; defaults to 9600, the value the template has always
  written — jumbo frames are optional on the O-RAN fronthaul, so the right
  value is per deployment).
- `processing`: `ru_mac_addr`, `du_mac_addr`, `vlan`, optional `interface_name`
  (the VLAN interface the transport flow references; defaults to the
  `uc-vlan<vlan>` the interface step creates).
- `endpoint`: `iq_bitwidth`, `compression_type`, `num_prb`,
  `frame_structure`, optional `prach_frame_structure` / `prach_num_prb`;
  the eAxC layout either as `dl_port_id` / `ul_port_id` / `prach_port_id`
  lists with the generated-name knobs `tx_endpoint_prefix` /
  `rx_endpoint_prefix` / `prach_endpoint_prefix` and `endpoint_index_base`,
  or as explicit `tx_endpoints` / `rx_endpoints` / `prach_endpoints`
  declarations (`[{name, eaxc_id}]`), which take precedence.
- `carrier`: `dl_arfcn`, `dl_freq`, `ul_arfcn`, `ul_freq`, `tx_gain`,
  `rf_bandwidth_hz`, optional `n_ta_offset` (Tc; default 25600) and
  `nof_carriers`.
- `tdd`: the pattern in OCUDU `tdd_ul_dl_cfg` terms (`scs_khz`,
  `dl_ul_tx_period`, `nof_dl_slots`, `nof_dl_symbols`, `nof_ul_slots`,
  `nof_ul_symbols`) or a raw `switching_points` list, optional
  `tdd_pattern_id` (default 1), and the toggles `pattern_upload` and
  `carrier_binding` (both default true; set them false for firmware that
  manages TDD from its own device configuration).
- `activation`: `state` (`ACTIVE` / `INACTIVE`) and
  `tolerate_reply_timeout` (default false; true turns an unanswered
  activation edit from an error into a warning).

## Derivations

The client computes DU-side configuration from what the O-RU advertises —
the reason Mplane exists:

- **Delay management** (`ofh_config_builder.build_ofh_timing`): the O-RU's
  `ru-delay-profile` (nanoseconds, per bandwidth/SCS — the entry matching
  the active carrier numerology is selected) plus fronthaul transport bounds
  yield the OCUDU `ru_ofh` timing windows in microseconds:

  ```
  T1a_min_x = T2a_min_x + T12_max      (DL transmit windows; x = up / cp-dl / cp-ul)
  T1a_max_x = T2a_max_x + T12_min
  Ta4_min   = Ta3_min   + T34_min      (UL reception window)
  Ta4_max   = Ta3_max   + T34_max
  ```

  Rounding is conservative: DL windows only tighten (min up, max down), the
  UL window only widens. `--get_config` prints the resulting gnb-yaml
  snippet; `--t12-min/--t12-max/--t34-min/--t34-max` supply the transport
  bounds in microseconds. The read is skipped, with an INFO line, when the
  O-RU does not list `o-ran-delay-management` in its yang-library.
- **TDD switching points** (`compute_tdd_switching_points`): exact integer
  arithmetic in o-ran-uplane-conf frame-offset units (1/1.2288 GHz ticks,
  10 ms frame = 12288000) from the OCUDU `tdd_ul_dl_cfg` field shape,
  covering the 3GPP TDD-UL-DL-ConfigCommon pattern space. Offsets land on
  **CP-inclusive TS 38.211 symbol boundaries** — symbols are not uniform
  (the first symbol of each half-subframe carries the extended CP), so a
  uniform slot/14 grid puts every intra-slot point mid-symbol and a
  boundary-validating O-RU rejects it. O-RUs that validate differently can
  bypass computation with a raw `switching_points` list
  (`[{direction, frame_offset[, switching_point_id]}]`; the
  `switching-point-id` follows list order unless every entry names its own:
  all-or-none, unique, uint16).
- **Frame parameters**: `compute_num_prb` (3GPP TS 38.104 table 5.3.2-1)
  and `compute_frame_structure` (FFT-size nibble | SCS nibble) replace
  hand-maintained tables.

## Supervision and sync

- `ru_controller.supervise(ru_config, interval, guard)`: notification-driven
  watchdog loop — resets on each supervision-notification, never on a blind
  timer. It blocks for the process lifetime, so it lives in the CLI module
  rather than in the `RuConfig` library class; `max_notifications=` bounds
  it for tests. `reset_supervision_watchdog(interval, guard)` returns the
  parsed RPC output (`next-update-at`, `error-message`): the O-RU may
  lawfully keep its own timers and say so. The reset is dispatched on
  `supervision_manager` (`RuConfig(..., supervision_manager=)`, defaulting
  to the command session): o-ran-supervision timers are per NETCONF
  session, held by the session that subscribed, so a client that subscribes
  on a second session must reset from that one — an O-RU answers a reset on
  any other session with an rpc-error and its watchdog starves. `supervise()`
  subscribes and reads notifications on that same session, sends no initial
  reset (the O-RU notifies on its own timers first), and logs the reply's
  `error-message` at WARNING when the O-RU kept its own timers.
- `get_sync_status(strict=)` / `wait_for_sync_locked(timeout)`: carrier
  activation requires a synchronized O-RU (WG4 activation precondition) and
  synchronization state is read-only on many O-RUs — the client can only
  wait, not configure. `--wait-sync-locked SECONDS` gates
  `--activate_carriers` accordingly. `get_array_carriers_state()` /
  `wait_for_carriers_ready(timeout)` read back the asynchronous carrier
  state (DISABLED -> BUSY -> READY): the readback, not the edit reply, is
  the activation receipt (`--wait-carriers-ready SECONDS`).
- Reads request `with-defaults=report-all` (RFC 6243) when the server's
  with-defaults capability lists that mode (as `basic-mode` or under
  `also-supported`): with basic-mode `explicit`, default-valued leaves such
  as a fresh carrier's `active` state are absent from readbacks unless
  report-all is requested, and ncclient refuses to send a mode the server
  did not list.

## Fault management

- `get_active_alarms(strict=)`: the O-RU's o-ran-fm active-alarm-list as
  plain dicts (`fault_id`, `fault_source`, `fault_severity`, `is_cleared`,
  `fault_text`, `event_time`, `affected_objects`); `strict=True` re-raises a
  failed read, as `get_sync_status` does, so a reconciling caller can tell
  "no alarms" from "could not read". `fm_parsers.parse_alarm_notification()`
  maps a live `alarm-notif` to the same dict. The client only reads; the
  adapter's resident session is what mirrors faults northbound
  ([mplane-service.md](mplane-service.md)).

## Roles

The client acts as one of two NACM account groups from the O-RAN WG4 M-plane
specification, Table 6.5-1 (`RuConfig(..., role=)`; CLI `--role`; default
`sudo`). `sudo` writes every module the client touches: `ietf-interfaces`
(with its `o-ran-interfaces` augments), `o-ran-processing-element`,
`o-ran-uplane-conf`, `o-ran-performance-management`, `o-ran-sync` and the
`o-ran-supervision` watchdog-reset RPC. `hybrid-odu` — the O-DU acting as the
Mplane client in the hybrid architecture — writes `o-ran-supervision`,
`o-ran-uplane-conf` and `o-ran-processing-element` (the table also grants it
`o-ran-delay-management` and `o-ran-module-cap`, which the client only reads)
and is read-only on `ietf-interfaces` / `o-ran-interfaces`, `o-ran-sync` and
`o-ran-performance-management`. The `smo` group is read-only on
`o-ran-uplane-conf`, `o-ran-delay-management` and `o-ran-module-cap`, so in a
hybrid deployment those writes can only come from the O-DU side.

A write the role may not perform is skipped before any RPC, with one INFO line
(`<edit>: <module> is not writable for role hybrid-odu (O-RAN WG4 M-plane
specification, Table 6.5-1); skipped, expected to be provisioned by the
SMO/NMS`): in `hybrid-odu`, `set_full_config()` skips the VLAN interface step
and applies everything else, while `--set_pm` / `configure_perf_measurement()`
and `set_oran_sync_config()` are skipped entirely. Reads and waits are
unaffected. Write methods return `True` when an edit was sent and `False` when
it was skipped (role or unadvertised feature); failures raise. An
`access-denied` rpc-error on a write the table does allow is logged as a NACM
denial (an account/role mismatch, not an O-RU rejection) and raised like any
other rpc-error. The adapter's resident session acts as its `--ru_role`
(`sudo` by default; see [mplane-service.md](mplane-service.md)), while the
`--ru_forward` path constructs its `RuConfig` as `sudo` and pushes the
forwarded payloads through `edit_config`, which is not role-gated — which is
why `--ru_role hybrid-odu` is refused together with `--ru_forward`.

```
# provision as the O-DU account of a hybrid deployment
./ru_controller.py --host <ru> -u <odu-user> -p <pass> --known-hosts <file> --role hybrid-odu --set_full_config ...
```

## CLI quick reference

The CLI verifies the O-RU's SSH host key against `--known-hosts` (default
`~/.ssh/known_hosts`); `--no-hostkey-verify` skips the check (lab use only).

```
# read everything + print the derived DU ru_ofh snippet
./ru_controller.py --host <ru> -u <user> -p <pass> --known-hosts <file> --get_config --t12-max 100 --t34-max 100

# full provisioning (defaults: legacy 4x4 eAxC layout)
./ru_controller.py --host <ru> -u <user> -p <pass> --known-hosts <file> --set_full_config \
    --ru_mac_addr ... --du_mac_addr ... --vlan ... \
    --iq_bitwidth 9 --compression_type STATIC --rf_bandwidth_hz 100000000 \
    --dl_arfcn ... --dl_freq ... --ul_arfcn ... --ul_freq ... --tx_gain ...

# 15 kHz with long PRACH: same as above plus
    --scs_khz 15 --rf_bandwidth_hz 20000000 --prach_frame_structure 188

# activation gated on PTP lock, then wait for the carriers to report READY
./ru_controller.py --host <ru> ... --activate_carriers --carrier_state ACTIVE \
    --wait-sync-locked 300 --wait-carriers-ready 60

# put the active carriers to sleep (energy saving) and wake them up again; without
# --set_carriers, --activate_carriers switches the carriers the O-RU already has
./ru_controller.py --host <ru> ... --activate_carriers --carrier_state SLEEP
./ru_controller.py --host <ru> ... --activate_carriers --carrier_state ACTIVE --wait-carriers-ready 120

# keep the supervision session alive / configure PM / list the active alarms
./ru_controller.py --host <ru> ... --supervise
./ru_controller.py --host <ru> ... --set_pm

# start every advertised measurement and print the results as "<metric> <value>"
# lines each notification-interval (--pm-interval, default 60 s) until Ctrl-C;
# --get_pm also feeds the supervision watchdog, since subscribing puts the O-RU
# in supervised mode
./ru_controller.py --host <ru> ... --set_pm --get_pm --pm-interval 10
./ru_controller.py --host <ru> ... --get_alarms
```

`--callhome` accepts an O-RU-initiated NETCONF call-home connection
(`--callhome-port`, default 4334) instead of dialing out. `--dry-run` prints
the rendered payloads without touching the O-RU. `--rpc_log FILE` records the
raw NETCONF conversation — every rpc, rpc-reply and notification as sent on
the wire — to FILE (both the CLI and the adapter accept it), which is the
primary evidence when a real O-RU rejects or ignores something.

## Known limits

- The CLI provisions the default eAxC layout; alternative port layouts and
  explicit endpoint names are library-level parameters of
  `set_full_config()`.
- Writable o-ran-sync configuration is attempted only on demand
  (`set_oran_sync_config()`) and is vendor-dependent; treat sync as
  read-only unless the O-RU documents otherwise.
- One-shot by design: nothing restarts a `--supervise` loop that lost its
  session; see [mplane-service.md](mplane-service.md) for the resident
  session.
