# agent-hardware-control-bridge

A stdlib-only HTTP service that gives an agent a small, fixed set of powers
over the optical drives and the Intel Arc B580, and no others:

| Power | How |
|---|---|
| open / close / cycle the tray | SCSI `START STOP UNIT` (LoEj bit) |
| set the spindle read speed | SCSI `SET CD SPEED` (KB/s) |
| report what's in the drive | `CDROM_DRIVE_STATUS`, capacity, `READ DISC STRUCTURE` |
| inspect the Intel Arc B580 | `GET /gpu/status` (read-only PCI/DRM/ReBAR state) |
| Tier 1 quick GPU reset | `POST /gpu/reset` (dynamic BDF: unbind → root-port reset → bind) |
| tiered live GPU recovery | `POST /gpu/recover` (root-port reset, 16 GiB ReBAR restore, remove/rescan) |
| clear a latched GPU block | `POST /gpu/unblock` (operator action after manual repair) |

Everything else — reading, imaging, ripping, model serving — is done by the
caller. The optical half never reads media data and never writes to a disc.
The GPU half never takes a request-supplied path or command: the B580 is
discovered by PCI ID under the fixed dedicated root port, and the caller must
stop GPU workloads before any reset/recover action.

The service was previously named `optical-control`; it was renamed to
`agent-hardware-control-bridge` when the fixed GPU recovery endpoint was added.
Version 1.2.0 replaces the fixed BDF assumption with dynamic discovery and
tiered live recovery. The old GitHub repo URL and GHCR image
(`ghcr.io/shadyhippo/optical-control`) may still resolve as a compatibility
fallback, but new deployments should use `agent-hardware-control-bridge`.

## Trusted internal network only

This service has **no authentication**. Every endpoint, including
`POST /gpu/recover` and `POST /gpu/unblock`, is callable without a token or
header by anything that can reach the container. It is designed for a trusted
internal Docker network: keep it there, never publish port 9000, and do not
expose it to untrusted networks.

## Why it exists (optical drives)

A container with `CAP_SYS_ADMIN` can eject a tray, but it can also mount,
ptrace and a dozen other things. A container with the docker socket can do
anything at all. This service needs neither for optical work: it opens four
device nodes read-write and issues three SCSI commands through `SG_IO`.

Motorised trays (most 5.25" burners) close themselves on `LoEj=1, Start=1`.
Manual trays (most slimline drives) ignore it — they eject but still need a
hand to close.

## GPU live recovery (Intel Arc B580, dynamic BDF)

The B580 sits behind its own onboard PCIe switch and exposes no usable
per-function reset method while bound. A plain unbind/bind is not enough when
`xe`/GuC declares it wedged; standard recovery resets through the dedicated
CPU root port (`0000:00:03.1`). The card's BDF **moves** when the root port is
re-enumerated (observed `0000:0a:00.0` → `0000:12:00.0`), so the service
discovers it on every request by `0x8086:0xe20b` under that root port. The
single hard requirement on hardware is that the card live below the configured
dedicated root port; `GPU_BDF` is an optional expected/pin override only.
Because the BDF can move during recovery, leave the pin empty unless you
explicitly want that preflight guard. A matching pin allows one recovery that
moves the BDF, after which status shows a `pin_mismatch` warning and the next
recovery refuses until the pin is updated or removed. A pin also cannot recover
a missing/unreadable GPU (identity cannot be verified), so do not pin it for
incident handling.

**16 GiB Resizable BAR is required.** On `xe`, Intel Level Zero rejects a
small-BAR GPU (256 MiB), so `xe` bound with a small BAR is not healthy. A live
recovery must restore BAR2 to 16 GiB via PCI config space, clear memory decode,
remove the dedicated root port, and rescan so the kernel allocates a fresh
16 GiB prefetch window.

```
GET  /gpu/status     read-only dynamic BDF + PCI/DRM/ReBAR/health state
POST /gpu/reset      Tier 1: unbind xe -> reset_subordinate -> bind xe (no body)
POST /gpu/recover    Tiered live recovery incl. 16 GiB ReBAR restore (no body)
POST /gpu/unblock    clear latched blocked/failure state (no body)
```

All three POST endpoints accept **no body** (`400` if any body/chunked
encoding or malformed headers, `413` if over 1 KiB) and no request-supplied
paths or commands.

### `POST /gpu/reset` (Tier 1 quick reset)

This is the backward-compatible quick action. It:

1. drains single-flight/cooldown/blocked checks and persists the attempt in
   `GPU_STATE_DIR/state.json` (default `/var/lib/agent-hardware-control-bridge`);
2. discovers the B580 by `8086:e20b` below `GPU_ROOT_PORT` (or fails closed if
   a matching ID exists outside that root port, if an explicit `GPU_BDF` pin
   does not match, if there are multiple matches, if the B580 itself is bound
   to a non-`xe` driver, or if any non-`pcieport` driver is bound to another
   sibling below the root port);
3. preflights readable PCI config identity, writable `xe` bind/unbind and
   `reset_subordinate`, the ReBAR capability/support, and the state directory
   before writing anything (`412 config_error` on a read-only/missing mount or
   unreadable config, `412 small_bar` if BAR2 is not 16 GiB — use
   `/gpu/recover` for that). The quick path only reads PCI config; writable PCI
   config is a `/gpu/recover` preflight requirement;
4. unbinds the GPU from `xe` if bound, waits for the driver link to clear;
5. writes `1` to the root port's `reset_subordinate`;
6. waits `GPU_RESET_SETTLE` (default 2 s), binds `xe` with retries, waits for
   the driver link and DRM nodes, and verifies the full healthy state
   (`xe` bound, identity, not `D3cold`, 16 GiB BAR, ReBAR size index 14,
   DRM sysfs render node). Container `/dev/dri` visibility is reported as a
   warning, not a health gate;
7. returns steps + final status and audits `gpu_reset`.

If an error occurs after unbind but before `reset_subordinate` is written, it
best-effort rebinds `xe` (`rollback_bind`). Once `reset_subordinate` has been
attempted (even if the write raised `-ETIME`/EROFS), or on any timeout
cancellation, it does not bind `xe` onto a possibly half-reset/wedged device;
`/gpu/recover` can bind it later. `/gpu/reset` does not attempt root-port
remove or ReBAR writes; use `/gpu/recover` when quick reset fails or BAR2 is
small.

### `POST /gpu/recover` (tiered live recovery)

Tiered, bounded recovery for the failure modes seen in production:

1. **Preflight** — state writable, PCI device discovery working, no sibling
   driver, `xe` bind/unbind, root-port `reset_subordinate`/`remove`/`reset`
   and global PCI `rescan` writable (root-port attrs are required when the
   root port exists), GPU PCI config writable and its ReBAR BAR2 16 GiB
   capability validated when the GPU is readable, and no stray
   `8086:e20b` outside the root port. Explicit `GPU_BDF` pins must match live
   discovery. Hardware-discovery errors and unsupported ReBAR on a readable
   GPU return `412` here; no hardware writes occur on a 412 refusal
   (state-directory probing may create/unlink a temporary file).
2. **Power tier (when needed)** — if the root port is missing, one global
   rescan; if the GPU is missing/unreadable/`D3cold`, unbind only the target
   B580 bound to `xe` (refuse unexpected sibling drivers), PM-reset the root
   port, re-discover; if the PM-reset write itself fails, continue to
   rediscover and fall through to remove/rescan when still unreadable; before
   root-port removal, re-validate/unbind drivers after the PM reset; if still
   unreadable, remove the dedicated root port, rescan, and wait for
   re-enumeration. Returns `tier=power_recovery` only if that tier actually
   ran and restored health.
3. **Tier 1** — if the GPU is readable with a 16 GiB BAR and bound to `xe`,
   run the quick standard unbind → `reset_subordinate` → bind → verify path.
   If it fails, escalate. A failed/`-ETIME` `reset_subordinate` write is not
   followed by a blind rollback bind onto a possibly half-reset device. If
   the quick tier fails before `reset_subordinate` is written, it is never
   reported as a `200 quick_reset` merely because the card remained
   structurally healthy; only a completed `reset_subordinate` (or a power
   tier that restored health) permits success.
4. **Bind existing** — if readable with a 16 GiB BAR and unbound, try binding
   `xe` and verifying (`tier=bind_existing`); a bind failure may enter the
   power tier.
5. **Rebar re-enumeration** — after any earlier tier, re-check discovery,
   ReBAR capability and PCI-config writability before unbinding (a failure
   here is `503 manual_required`, not a late `412`); ensure all drivers below
   the root are unbound, but only the target B580 on `xe` is allowed
   (siblings fail closed). Discover BAR2's ReBAR capability from PCI config
   space (no hardcoded offset), validate BAR index 2 and the 16 GiB
   supported-size bit, preserve all non-size control bits, set size index 14,
   verify readback, and clear only the command register's Memory Space Enable
   bit while unbound (even if BAR2 was already 16 GiB). Then remove **only**
   `0000:00:03.1`, wait, trigger `/sys/bus/pci/rescan`, wait for the new BDF
   to appear/readable, bind `xe` if the kernel did not, wait for DRM nodes,
   and verify full health (`tier=rebar_reenumerate`). ReBAR control/command
   are rolled back if root removal fails or is cancelled before removal. Once
   root removal succeeds, the remove→rescan section is critical and continues
   even if the request times out. A failed rescan write after successful
   removal returns `500 reset_failed` with `pending_rescan: true` and the
   same do-not-power-cycle guidance as `504`; post-rescan bind/DRM failures
   return `503 manual_required` (`reason=bind_after_rescan_failed` or
   `drm_after_rescan_failed`), and final verification failures return
   `503 manual_required` (`reason=rebar_not_restored` for a small/unrestored
   BAR, otherwise `verify_after_rescan_failed`).
6. **Manual-required stop** — if the root port does not return, config space
   remains unreadable, PCI config becomes unwritable, an unexpected sibling
   driver appears after hardware writes, ReBAR 16 GiB is unavailable after
   the power tier, or re-enumeration does not restore a 16 GiB BAR, stop
   without looping and return `503 code=manual_required` (and persist a
   blocked state). Host reboot/power cycle or operator `POST /gpu/unblock`
   (after repair) is required. The recovery is strictly bounded (at most two
   power-tier passes and one ReBAR re-enumeration pass per request).

ReBAR details used by the sidecar: it walks the PCIe extended capability list
for capability ID `0x15` (ReBAR), finds the entry whose control BAR index is
2, reads the raw capability register and normalizes the supported-size bitmap
with `(cap & 0xfffffff0) >> 4` (bit 14 = 16 GiB), reads/writes control at
`capability + 8` (B580 currently reports cap offset `0x420`, BAR2 control
`0x428`), preserves bits outside `0x1f00`, and checks readback. PCI config
space is accessed with Python `os.pread`/`os.pwrite` on sysfs `config` — no
subprocess/shell and no `setpci` dependency in the image.

### `POST /gpu/unblock`

Clears the persisted `blocked` flag, `blocked_reason`, failure counter and
cooldown timestamp, and clears in-memory `reset_stuck`. It performs no hardware
access. Use it only after fixing the underlying problem (or after a manual
successful bind/recovery). It returns `{ok, blocked, state, status}`. If a
timed-out recovery worker still holds the single-flight lock (for example a
kernel/config write that never returned), `/gpu/unblock` returns `409 busy`
until that worker exits or the sidecar/host is restarted.

### Persistent state and anti-thrash

State is a JSON file in `GPU_STATE_DIR` (compose mounts a named volume at
`/var/lib/agent-hardware-control-bridge`; `/tmp` is not acceptable because the
container root is read-only and state must survive restarts). The state file
records `boot_id`, `last_attempt_epoch`, `last_success_epoch`, `fail_count`,
`blocked`, `blocked_reason`, `last_bdf`, `last_action`. A host reboot changes
`boot_id` and automatically clears old cooldown/block/failure state. Without
`/gpu/unblock` or a reboot, 3 consecutive failed attempts (`GPU_MAX_FAILURES`)
latch `blocked`; while blocked, POST actions return `503 manual_required`
without touching hardware.

`GPU_RESET_COOLDOWN` (default 60 s) is persisted when an attempt finishes;
if the process crashes mid-attempt the recorded start time governs. Busy,
cooldown and preflight `412` refusals do not arm it. One reset/recover
operation runs at a time across both endpoints (`409 busy`). Cooldown and
blocked state survive sidecar restarts. A timeout for the whole operation
(`GPU_RESET_TIMEOUT`, default 180 s) returns `504 stuck`, sets a cancellation
event so the worker performs no further hardware steps **except** an
already-started root-port remove→rescan critical section, which is allowed to
finish in the background (a cancel before removal still rolls back ReBAR; a
cancel after removal never skips rescan). The `504` response includes partial
steps captured at the timeout instant and classifies an in-flight remove/rescan
step, a pending rescan, or an enumerated-but-unverified card with specific
do-not-power-cycle guidance. It latches `reset_stuck`/blocked state and is
authoritative even if the current blocked write later returns. After a sidecar
restart that persisted block surfaces as `503 manual_required`
(`blocked_reason=reset_stuck`) rather than `504`; host power cycle is required
only for a truly wedged kernel write.

### `GET /gpu/status` and health fields

Dynamic fields include:

- `bdf`, `configured_bdf` (optional pin or null), `pin_mismatch`,
  `root_port`, `root_port_present`, `discovered_by`, `present`,
  `under_root_port`, `outside_root_port_matches` (stray `8086:e20b` devices
  elsewhere)
- `driver`, `bound`, `power_state`, `config_readable` (reads PCI config
  identity, not just sysfs vendor/device), `config_writable`,
  `vendor`, `device`, `identity_match` (PCI config identity; false when config
  is unreadable), `root_port_children`, `root_port_other_drivers`
- `bar2_size_bytes`, `bar2_size_human`, `bar2_start`/`bar2_end`/`bar2_flags`,
  `bar2_ok`
- `rebar_cap_offset`, `rebar_ctrl_offset`, `rebar_cap_raw`,
  `rebar_supported_mask`, `rebar_supported_16g`, `rebar_ctrl`,
  `rebar_bar_index`, `rebar_size_index`, `rebar_size_bytes`,
  `rebar_size_human`, `rebar_info_present`, `rebar_writable`
- `drm_nodes`, `drm_sysfs_cards`, `drm_sysfs_renders`, `drm_dev_nodes`
  (`exists` / `char_device` under `/dev/dri`, diagnostic only; missing
  container dev nodes are warnings and do not trigger escalation)
- `root_port_prefetch_window` (from bridge config registers),
  `root_port_link_speed`, `root_port_link_width`, `root_port_max_link_speed`,
  `root_port_max_link_width`; `endpoint_link_speed`, `endpoint_link_width`,
  `endpoint_max_link_speed`, `endpoint_max_link_width`; note endpoint
  `2.5 GT/s x1` is normal for this B580's internal switch, while the external
  root-port link is `8.0 GT/s x8`
- `sysfs_writable` (`unbind`, `bind`, `reset_subordinate`, `remove`, `reset`,
  `rescan`), `state_writable`
- `health` (`healthy`/`degraded`), `issues` (e.g. `root_port_missing`,
  `gpu_missing_under_root_port`, `driver_none`, `power_D3cold`,
  `config_unreadable`, `small_bar2:...`, `rebar_capability_missing`,
  `rebar_size_index:...`, `missing_render_sysfs_node`,
  `gpu_outside_root_port`, `discovery_error`, `sibling_driver:...`), and
  `warnings` (non-gating diagnostics such as `configured_bdf_mismatch` or
  `missing_dev_node:...`)
- `reset_in_progress`, `reset_stuck`, `reset_step`, `reset_mode`,
  `reset_elapsed_s`, `reset_stuck_s`, `last_reset_ago_s`,
  `cooldown_remaining_s`, `last_success_ago_s`, `blocked`, `blocked_reason`,
  `consecutive_failures`, `max_failures`, `last_action`, `last_bdf`.

### Response contract (both `/gpu/reset` and `/gpu/recover`)

| Code | Meaning | Caller action |
|---|---|---|
| `200` | recovery completed; `steps` + final `status` (+ `mode`, `tier`, `bdf`) | verify `zeInit` / restart GPU service |
| `400` | request had a body, chunked `Transfer-Encoding`, malformed/conflicting `Content-Length`, or truncated body (nothing attempted) | send no body |
| `413` | declared body exceeded 1 KiB (nothing attempted) | send no body |
| `409` `code=busy` | another reset/recover/unblock is in progress | wait/retry; do **not** power-cycle |
| `412` `config_error` / `identity_mismatch` / `sibling_driver` / `small_bar` | preflight refusal or wrong target/topology; no hardware writes (state dir may be probed) | fix compose/driver/config; for `small_bar` use `/gpu/recover` |
| `429` `code=cooldown` + `Retry-After` / `retry_after` | inside persisted cooldown | wait given seconds |
| `500` `code=config_error` | invalid configured `GPU_ROOT_PORT`/`GPU_BDF` (startup validation also refuses to start the service); no hardware writes | fix configuration |
| `500` `code=reset_failed` + `steps` (`pending_rescan: true` when root removal succeeded but the rescan write failed) | recovery failed after starting; may include rollback of Tier 1 pre-bus-reset failure. With `pending_rescan`, do **not** power-cycle first: run a global PCI rescan / let host autoheal finish, then `POST /gpu/unblock` after verifying health | inspect steps/dmesg; retry `/gpu/recover` within policy or escalate |
| `503` `code=manual_required` (`manual_required: true`/`blocked: true`, `reason`, `steps`) | latched blocked state or recovery stopped needing operator/host reboot/power cycle (including post-rescan `bind_after_rescan_failed`/`drm_after_rescan_failed` and unreadable/sibling states) | repair, then `/gpu/unblock` or alternate host script; do not loop |
| `504` `code=stuck` + partial `steps` | whole recovery did not finish within `GPU_RESET_TIMEOUT` (default 180 s); remaining steps cancelled, stuck + blocked latched. If the timeout landed in an in-flight `remove_root_port*`/rescan critical section, after removal, or while the card is re-enumerated but unbound/unverified, the error names that state and warns do **not** power-cycle first: let the sidecar/host rescan finish, then `POST /gpu/unblock` and `POST /gpu/recover` (bind existing if unbound) | inspect steps/dmesg; host power cycle only for a truly wedged kernel write; `POST /gpu/unblock` after repair |

### Safety and operational rules

- **The caller must stop GPU workloads first** (Strata/llama/xe-serve/any
  OpenVINO process). The sidecar cannot see/stop other containers' processes;
  a reset/recovery wipes VRAM and contexts. Restart workloads only after
  verification. While the CodeContainer `/dev/dri` mount is stale, start/stop
  Strata through `/root/Projects/strata-qwen4/serve-service-ns.sh` (rebuilds
  `/root/fake-dev` from sysfs); the permanent fix is the live `/dev/dri`
  directory mount noted in `GPU_LIVE_RECOVERY_TODO.md`.
- Only the dedicated B580 root port subtree is targeted. Sibling drivers
  (`snd_hda_intel`, etc.) are refused with `412 sibling_driver`; only the
  target B580 bound to `xe` is ever unbound. The current HDMI-audio function
  is unbound. If `snd_hda_intel` ever binds to it (`8086:e2f7`), unbind that
  audio function on the host first to restore recovery; do not make the
  scripts unbind siblings automatically.
- Removing/rescanning `0000:00:03.1` is live PCI surgery. It does not touch
  host network/storage. The one deliberate exception to strict subtree scope
  is `/sys/bus/pci/rescan` (a global PCI bus rescan), required after removing
  the root port so the kernel re-enumerates it and allocates a fresh 16 GiB
  window; it is low-risk on this host but is a global bus operation. The
  sidecar does not know whether the root port is truly dedicated — keep
  `GPU_ROOT_PORT` fixed to `0000:00:03.1` on this host and never point it at
  a bridge with other devices.
- `GPU_BDF` defaults to empty (dynamic discovery). If set, it is an expected
  preflight pin; a mismatch returns `412 identity_mismatch` before any write.
  A successful recovery that moves the BDF leaves a `pin_mismatch` warning and
  blocks the next recovery until the pin is updated/removed. A pin cannot
  recover a missing/unreadable GPU. Update any old compose that pinned
  `0000:0a:00.0`.
- Benign B580 noise that must not trigger recovery: `PCODE Mailbox failed: 1
  Illegal Command`/`Failed to read power limits` at bind, `Can't init xe mei
  late bind`, `Cannot find any crtc or sizes`, fused-off slice messages,
  endpoint `2.5 GT/s x1`, and the stale Unraid GPU widget (`i915`/no data).
- The sidecar has no kernel-log wedge signal; callers/host script detect
  wedge signatures in `dmesg` and decide when to invoke recovery. A
  structurally healthy GPU can still be wedged in `xe`; `/gpu/recover` still
  performs Tier 1 when called (unless a power tier restores health first).
- `POST /gpu/reset`/`/gpu/recover` are **not** exercised by `smoke.sh`
  (real hardware). Smoke is read-only by default; optical POST mutations
  require `SMOKE_OPTICAL_MUTATE=1`. GPU body-rejection checks run only when
  live `/capabilities` reports version `>= 1.2.0`, so an older deployed build
  cannot be triggered by `POST /gpu/reset`. Any 5xx fails smoke.
  `python3 -m unittest discover -s tests` covers simulated sysfs trees:
  dynamic BDF discovery, narrow path enforcement, ReBAR bit preservation and
  unsupported-mask refusal, PM-reset/remove-rescan paths, D3cold/unreadable
  GPU, sibling-driver refusal, persistent cooldown/blocked state, timeout
  cancellation/stuck, ReBAR rollback, unblock, malformed/body rejection, and
  host-script status/config/unblock simulations. Live use should still be
  supervised with the GPU idle and dmesg open.
- Audit entries are kept in memory (last 500) **and** printed one JSON line
  (`audit {...}`) to stdout for Docker logs. Recovery entries include
  `old_bdf`/`new_bdf`, final BAR2/ReBAR/health fields (on success), and
  per-step timing/ReBAR details; refusals and failures include error/step
  records.

## API

All responses are JSON. There is no authentication: no token or header is
needed or checked.

```
GET  /health                    liveness + configured drives (+ service/version/capabilities link)
GET  /capabilities              tokenless capabilities/v1 manifest (actions, endpoints, limits)
GET  /drives                    tray state + capacity for every drive
GET  /drive/{id}                 same, one drive
GET  /drive/{id}/disc            media type, ADIP/media ID, region + CSS flag
GET  /drive/{id}/identity        INQUIRY: vendor, model, firmware, serial
GET  /drive/{id}/health          LOG SENSE: read/write error counters, temperature
GET  /drive/{id}/profiles        GET CONFIGURATION: supported media profiles
GET  /drive/{id}/speed           current spindle speed (GET CD SPEED)
POST /drive/{id}/open            open the tray
POST /drive/{id}/close           close it (motorised trays)
POST /drive/{id}/cycle?wait=4    open, wait, close, then wait for the disc
                                (&speed=dvd4x re-applies a cap afterwards)
POST /drive/{id}/speed           {"kbps": 5540} or {"preset": "dvd4x"}
POST /drive/{id}/diag            run each command once, report EPERM/status
GET  /gpu/status                dynamic B580 PCI/DRM/ReBAR/health state (read-only)
POST /gpu/reset                 Tier 1 quick B580 reset (no body)
POST /gpu/recover               tiered live recovery incl. 16GiB ReBAR (no body)
POST /gpu/unblock               clear latched blocked/failure state (no body)
GET  /audit                     last 500 actions, with timestamps
```

`{id}` is either a drive name (`sr0`) or an index into the current list
(0, 1, …). `/` is not accepted in the URL path segment. The service re-discovers
`/dev/sr*` on every request, so a drive added later needs no redeploy — as long
as the device cgroup allows major 11.

### Capability discovery

`GET /capabilities` returns a tokenless `capabilities/v1` manifest for agents:

```json
{
  "schema": "capabilities/v1",
  "service": "agent-hardware-control-bridge",
  "version": "1.2.0",
  "auth": {"required": false, "scheme": "none"},
  "warning": "No authentication: trusted internal Docker network only; never publish port 9000.",
  "trusted_network_only": true,
  "health": "/health",
  "capabilities": [
    {"name": "optical_drives", "actions": ["drive.tray.open", "..."],
     "endpoints": ["GET /drives", "..."],
     "limits": {"drives": ["/dev/sr0"], "pinned": false,
                "optical_block_major": 11, "presets_kbps": {"dvd4x": 5540}}},
    {"name": "gpu_status", "endpoints": ["GET /gpu/status"],
     "limits": {"discovery": "pci_id_under_root_port",
                "configured_bdf": null, "dynamic_bdf": true,
                "root_port": "0000:00:03.1",
                "expected_device": "0x8086:0xe20b",
                "bar2_required_bytes": 17179869184, "rebar_required": true}},
    {"name": "gpu_reset", "endpoints": ["POST /gpu/reset"],
     "limits": {"mode": "quick_tier1", "dynamic_bdf": true,
                "fixed_root_port": "0000:00:03.1",
                "expected_device": "0x8086:0xe20b",
                "single_flight": true, "cooldown_s": 60.0,
                "timeout_s": 180.0, "max_failures": 3,
                "persistent_state": true, "refuses_small_bar": true,
                "caller_must_stop_gpu_workloads": true}},
    {"name": "gpu_recover", "endpoints": ["POST /gpu/recover"],
     "limits": {"mode": "tiered_live", "dynamic_bdf": true,
                "may_remove_readd_root_port": true,
                "requires_16g_rebar": true,
                "manual_required_http": 503, "persistent_state": true}},
    {"name": "gpu_unblock", "endpoints": ["POST /gpu/unblock"],
     "limits": {"requires_no_body": true}},
    {"name": "audit", "endpoints": ["GET /audit"],
     "limits": {"max_entries": 500}}
  ]
}
```

Read it before acting; do not rely on a cached drive list or topology. `/health`
still returns the original `{ok, drives, pinned}` keys and adds `service`,
`version`, and a `capabilities` link.

Every path is validated: it must be a block device whose major number is 11
(optical). `/dev/sda1` is refused with a clear error, not an EPERM mystery.

Presets (KB/s, the unit `SET CD SPEED` uses): `max`, `dvd2x`, `dvd4x`,
`dvd6x`, `dvd8x`, `bd1x`, `bd2x`, `bd4x`, `bd6x`.

### Examples

```sh
curl -s http://agent-hardware-control-bridge:9000/drives
curl -s -XPOST http://agent-hardware-control-bridge:9000/drive/1/cycle
curl -s -XPOST http://agent-hardware-control-bridge:9000/drive/1/speed -d '{"preset":"dvd4x"}'
curl -s -XPOST http://agent-hardware-control-bridge:9000/drive/1/speed -d '{"kbps":9000}'
curl -s http://agent-hardware-control-bridge:9000/drive/0/disc

curl -s http://agent-hardware-control-bridge:9000/gpu/status
curl -s -XPOST http://agent-hardware-control-bridge:9000/gpu/reset
curl -s -XPOST http://agent-hardware-control-bridge:9000/gpu/recover
curl -s -XPOST http://agent-hardware-control-bridge:9000/gpu/unblock
```

## Permissions

`compose.example.yaml` mounts `/dev` so new drives are visible without an edit,
and then restricts what can be **opened** with device cgroup rules:

```
b 11:* rwm     optical block devices only
c 189:* rwm    usbfs, for USBDEVFS_RESET
```

The mount lets the container *see* nodes; the cgroup decides what it may open.
Array and pool disks are major 8 and are refused by the kernel, whatever the
API is asked to do. `SYS_RAWIO` is granted for raw SCSI to those devices and
`SYS_ADMIN` for the GPU PCI/sysfs recovery path; there is no docker socket and
`read_only: true`.

Dynamic BDF discovery plus root-port remove/rescan and ReBAR config writes need
two writable sysfs mounts because `/sys/bus/pci/devices/*` are symlinks into
`/sys/devices/pci0000:00/...`:

```yaml
    volumes:
      - type: bind
        source: /dev
        target: /dev
      - type: bind
        source: /sys/bus/pci
        target: /sys/bus/pci
        read_only: false
      - type: bind
        source: /sys/devices/pci0000:00
        target: /sys/devices/pci0000:00
        read_only: false
      - type: volume
        source: agent-hardware-control-bridge-state
        target: /var/lib/agent-hardware-control-bridge
```

The rest of `/sys` remains the container's normal read-only view, enough to
read `/sys/class/drm`, root-port/GPU symlinks and other diagnostics.
`SYS_ADMIN` is required because `reset_subordinate_store()` and config-space
writes check capability; **`CAP_SYS_ADMIN` is broad** and these mounts are
broader than the old fixed two-directory binds. A compromised process inside
this container could exceed the intended write set. Keep the container on a
trusted internal Docker network with no published ports, keep the code minimal,
and do not give it the Docker socket. The service code writes only fixed
attributes for the discovered B580, its dedicated root port and the PCI bus
rescan/config path; it never accepts request paths.

If those scoped sysfs mounts are rejected by your Docker/Unraid version,
`/sys:/sys:rw` works as a broader fallback. Check `GET /gpu/status`:
`sysfs_writable` (`unbind`, `bind`, `reset_subordinate`, `remove`, `reset`,
`rescan`), `config_writable`, and `state_writable` must be true before the
corresponding action; otherwise the action refuses with `412 config_error`
before any hardware write.

USB reset resolves the usbfs node from `/dev/srN` at call time and refuses any
device that does not belong to an optical drive — so it can never reset the
Unraid boot flash or the UPS, even though `c 189:*` is broad at the kernel
level.

`SYS_RAWIO` is already granted unconditionally in `compose.example.yaml`
(needed for raw SCSI to the allowed optical devices). If `POST /drive/N/diag`
still reports `EPERM` for `set_cd_speed_max` or `start_stop_unit`, the kernel's
`SG_IO` command whitelist is refusing the CDB; adjust the host kernel policy
rather than adding capabilities.

## Building

```sh
SHA=$(git rev-parse HEAD)
buildah bud \
  -t "ghcr.io/shadyhippo/agent-hardware-control-bridge:${SHA}" \
  -t ghcr.io/shadyhippo/agent-hardware-control-bridge:latest .
buildah push "ghcr.io/shadyhippo/agent-hardware-control-bridge:${SHA}"
buildah push ghcr.io/shadyhippo/agent-hardware-control-bridge:latest
```

On the Unraid host, `docker compose up -d --build` works equally well.
