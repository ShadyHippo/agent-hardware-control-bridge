# agent-hardware-control-bridge

A ~350-line stdlib HTTP service that gives an agent a small, fixed set of
powers over the optical drives and the Intel Arc B580, and no others:

| Power | How |
|---|---|
| open / close / cycle the tray | SCSI `START STOP UNIT` (LoEj bit) |
| set the spindle read speed | SCSI `SET CD SPEED` (KB/s) |
| report what's in the drive | `CDROM_DRIVE_STATUS`, capacity, `READ DISC STRUCTURE` |
| inspect the Intel Arc B580 | `GET /gpu/status` (read-only sysfs) |
| unwedge/reset the Intel Arc B580 | `POST /gpu/reset` (fixed unbind → bus reset → bind) |

Everything else — reading, imaging, ripping, model serving — is done by the
caller. The optical half never reads media data and never writes to a disc.
The GPU half never takes a request-supplied path or command: the target PCI
addresses are fixed by configuration.

The service was previously named `optical-control`; it was renamed to
`agent-hardware-control-bridge` when the fixed GPU recovery endpoint was added.
The old GitHub repo URL and GHCR image (`ghcr.io/shadyhippo/optical-control`)
may still resolve as a compatibility fallback, but new deployments should use
`agent-hardware-control-bridge`.

## Trusted internal network only

This service has **no authentication**. Every endpoint, including
`POST /gpu/reset`, is callable without a token or header by anything that can
reach the container. It is designed for a trusted internal Docker network:
keep it there, never publish port 9000, and do not expose it to untrusted
networks.

## Why it exists (optical drives)

A container with `CAP_SYS_ADMIN` can eject a tray, but it can also mount,
ptrace and a dozen other things. A container with the docker socket can do
anything at all. This service needs neither for optical work: it opens four
device nodes read-write and issues three SCSI commands through `SG_IO`.

Motorised trays (most 5.25" burners) close themselves on `LoEj=1, Start=1`.
Manual trays (most slimline drives) ignore it — they eject but still need a
hand to close.

## GPU reset (Intel Arc B580)

The B580 sits behind its own onboard PCIe switch (`0000:08:00.0`/`0000:09:01.0`),
and the GPU endpoint (`0000:0a:00.0`) exposes no per-function reset method
(`reset_method` is empty). When the `xe` driver declares it wedged, a plain
unbind/bind is not enough; the card needs a secondary-bus reset through its CPU
root port (`0000:00:03.1`). That is exactly what this endpoint does:

```
GET  /gpu/status     read-only PCI/DRM state of the B580
POST /gpu/reset      unbind xe -> reset_subordinate -> sleep 2 -> bind xe
```

`POST /gpu/reset` takes no arguments or body. It:

1. checks that `0000:0a:00.0` is under root port `0000:00:03.1` and reports
   `vendor:device` `0x8086:0xe20b`;
2. verifies the `unbind`, `bind` and `reset_subordinate` sysfs attributes are
   actually writable in the container (`412 config_error` before any write if
   one is missing or on a read-only mount);
3. unbinds `0000:0a:00.0` from `xe` (if bound) and waits for the driver link
   to clear;
4. writes `1` to `/sys/bus/pci/devices/0000:00:03.1/reset_subordinate`;
5. waits 2 s (`GPU_RESET_SETTLE`);
6. binds `0000:0a:00.0` to `xe` (with bounded retries), waits for the driver
   link and DRM nodes to appear, and verifies the device identity and `xe`
   binding;
7. returns JSON with each step and final status, and writes a `gpu_reset`
   entry to `/audit`.

The reset runs in a worker thread capped by `GPU_RESET_TIMEOUT` (default 90 s;
the HTTP server is `ThreadingHTTPServer`, so optical routes and `/gpu/status`
keep answering during a reset). Expected duration is normally a few seconds;
worst case with all waits/retries plus firmware probe is ~45 s, so callers
should use an HTTP timeout of at least 120 s.

Response contract:

| Code | Meaning | Caller action |
|---|---|---|
| `200` | reset completed, `steps` + `status` | verify `zeInit`, restart GPU service |
| `400` | request had a body or chunked `Transfer-Encoding` (reset not attempted) | send no body |
| `409` `code=busy` | another reset is in progress (not stuck) | wait/retry; do **not** power-cycle |
| `412` `code=config_error` / `identity_mismatch` / `sibling_driver` | wrong target/topology, unreadable identity, another driver bound below the root port, or a required sysfs path missing/read-only; nothing was written | fix compose/driver/config; do **not** power-cycle |
| `429` `code=cooldown` + `Retry-After` / `retry_after` | inside the 60 s cooldown (`GPU_RESET_COOLDOWN`) | wait the given seconds; do **not** power-cycle |
| `500` `code=reset_failed` + `steps` | unbind/reset/bind/probe failed after starting; if failure came before the bus reset, `rollback_bind` restores `xe` | check dmesg; a full host power cycle is the fallback |
| `504` `code=stuck` + partial `steps` | a kernel sysfs write did not return within `GPU_RESET_TIMEOUT`; `reset_stuck` is latched in `/gpu/status` and the lock stays held | full host power cycle (authoritative, even if the worker later completes) |

`GET /gpu/status` exposes `reset_in_progress`, `reset_stuck`, `reset_step`,
`reset_elapsed_s`, `last_reset_ago_s`, `cooldown_remaining_s`,
`under_root_port`, `root_port_other_drivers` and `sysfs_writable` (`unbind`,
`bind`, `reset_subordinate`) so a caller can distinguish "slow/in progress"
from "stuck" and spot an unwritable container mount before resetting. A reset
that straddles the timeout boundary may late-complete after a `504`; treat the
`504` as authoritative and
power-cycle. Cooldown is measured from the end of the attempt; busy, cooldown
and `412` refusals do not arm it.

Safety/lifecycle rules:

- **The caller must stop GPU workloads first** (Strata/llama/xe-serve/any
  OpenVINO process). The helper cannot see processes in other containers'
  PID namespaces. A reset wipes VRAM and all GPU contexts.
- One reset at a time (in-process lock), and a 60 s cooldown
  (`GPU_RESET_COOLDOWN`) after an attempt starts. Busy, cooldown and
  `412` refusals do not extend it; invalid/mismatched targets and unwritable
  sysfs paths are refused before any write and do not consume it. Cooldown,
  lock and stuck state are in memory and reset if the container restarts.
- All three sysfs attributes are preflight-opened for writing before `xe` is
  unbound. If an error happens after unbind but before the bus reset, the
  service best-effort rebinds `xe` (`rollback_bind`) instead of leaving the
  GPU unbound. A stuck/timed-out write is left alone: the bus state is
  uncertain and the `504` contract requires a power cycle.
- `reset_subordinate` resets the **whole root-port subtree** — on this B580
  that is the card's PCIe switch, GPU and HDMI-audio function (`0000:0b:00.0`,
  currently unbound; no other devices live behind `0000:00:03.1`). The service
  verifies the GPU is actually below the configured root port and **fails
  closed (412 `sibling_driver`) if any non-`pcieport` driver is bound to
  another device below that root port** (e.g. `snd_hda_intel` on the audio
  function). Unbind such a driver before resetting, or adjust the target.
- DRM minors increment after every hot reset (`card1/renderD129` →
  `card2/renderD130` …). Containers that consume the GPU should bind-mount
  `/dev/dri` as a live directory and allow DRM minors
  (`device_cgroup_rules: ["c 226:* rwm"]`), and use the stable
  `/dev/dri/by-path/pci-0000:0a:00.0-render` link for fixed paths; then no
  container recreate is needed after a reset.
- The fixed target defaults to `GPU_BDF=0000:0a:00.0` and
  `GPU_ROOT_PORT=0000:00:03.1`; override only in the operator-controlled
  compose environment, never per request. A wrong/moved topology fails closed.
- `200` means the driver rebound and DRM nodes exist, not that userspace is
  healthy: the caller should verify `zeInit` after restarting the GPU service
  and cap reset attempts (cooldown-spaced) before falling back to a power
  cycle rather than looping on `200` against a re-wedging GPU.
- If the service is killed mid-reset (SIGTERM between unbind and bind), `xe`
  can be left unbound; the host power-cycle fallback (or manual bind) applies.
- A `412 identity_mismatch` where `/gpu/status` shows `vendor`/`device` as
  `0xffff`/`0x0000`, or a missing `GPU_BDF` path while the root port exists,
  means the card has dropped off the bus or its config space is unreadable —
  fix the hardware/power-cycle rather than the config. A `412 sibling_driver`
  means a driver such as `snd_hda_intel` is bound to another function below
  the root port; the helper has no write access to other drivers, so unbind or
  blacklist that driver on the host (or retry after it is gone) before reset.
- The reset path is **not** exercised by `smoke.sh` (it is real hardware).
  `python3 -m unittest discover -s tests` covers the reset path against a
  simulated sysfs tree. Live resets should be supervised with the GPU idle and
  `dmesg` open, and the power-cycle fallback available.
- `audit` entries are kept in memory (last 500) **and** printed as one JSON
  line (`audit {...}`) to stdout so Docker logs retain them across restarts.

## API

All responses are JSON. There is no authentication: no token or header is
needed or checked.

```
GET  /health                    liveness + configured drives (+ service/version/capabilities link)
GET  /capabilities              tokenless capabilities/v1 manifest (actions, endpoints, limits)
GET  /drives                    tray state + capacity for every drive
GET  /drive/{n}                 same, one drive
GET  /drive/{n}/disc            media type, ADIP/media ID, region + CSS flag
GET  /drive/{n}/identity        INQUIRY: vendor, model, firmware, serial
GET  /drive/{n}/health          LOG SENSE: read/write error counters, temperature
GET  /drive/{n}/profiles        GET CONFIGURATION: supported media profiles
GET  /drive/{n}/speed           current spindle speed (GET CD SPEED)
POST /drive/{n}/open            open the tray
POST /drive/{n}/close           close it (motorised trays)
POST /drive/{n}/cycle?wait=4    open, wait, close, then wait for the disc
                                (&speed=dvd4x re-applies a cap afterwards)
POST /drive/{n}/speed           {"kbps": 5540} or {"preset": "dvd4x"}
POST /drive/{n}/diag            run each command once, report EPERM/status
GET  /gpu/status                B580 PCI/DRM state (read-only)
POST /gpu/reset                 fixed B580 wedge reset (no arguments)
GET  /audit                     last 500 actions, with timestamps
```

`{n}` is either a drive name (`sr0`, `/dev/sr0`) or an index into the current
list (0, 1, …). The service re-discovers `/dev/sr*` on every request, so a drive
added later needs no redeploy — as long as the device cgroup allows major 11.

### Capability discovery

`GET /capabilities` returns a tokenless `capabilities/v1` manifest for agents:

```json
{
  "schema": "capabilities/v1",
  "service": "agent-hardware-control-bridge",
  "version": "1.1.0",
  "auth": {"required": false, "scheme": "none"},
  "health": "/health",
  "capabilities": [
    {"name": "optical_drives", "actions": ["drive.tray.open", "..."],
     "endpoints": ["GET /drives", "..."],
     "limits": {"drives": ["/dev/sr0"], "pinned": false,
                "optical_block_major": 11, "presets_kbps": {"dvd4x": 5540}}},
    {"name": "gpu_status", "endpoints": ["GET /gpu/status"],
     "limits": {"fixed_bdf": "0000:0a:00.0",
                "fixed_root_port": "0000:00:03.1",
                "expected_device": "0x8086:0xe20b"}},
    {"name": "gpu_reset", "endpoints": ["POST /gpu/reset"],
     "limits": {"fixed_bdf": "0000:0a:00.0", "single_flight": true,
                "cooldown_s": 60.0, "timeout_s": 90.0,
                "caller_must_stop_gpu_workloads": true}},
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
`SYS_ADMIN` for the fixed GPU reset path; there is no docker socket, no host
path mounts beyond the two sysfs directories below, and `read_only: true`.

For the GPU reset endpoint the compose file binds only the two sysfs
directories that need writes. Use the long volume syntax — the PCI address
contains colons, which the short `src:dst:rw` form cannot parse:

```yaml
    volumes:
      - type: bind
        source: /dev
        target: /dev
      - type: bind
        source: /sys/bus/pci/drivers/xe
        target: /sys/bus/pci/drivers/xe
        read_only: false
      - type: bind
        source: /sys/bus/pci/devices/0000:00:03.1
        target: /sys/bus/pci/devices/0000:00:03.1
        read_only: false
```

The rest of `/sys` stays the container's normal read-only view, which is enough
to read vendor/device/driver/power/reset_method and `/sys/bus/pci/devices/
0000:0a:00.0/drm/*`. `SYS_ADMIN` is required because
`reset_subordinate_store()` checks `capable(CAP_SYS_ADMIN)`. **Be clear that
`CAP_SYS_ADMIN` is broad**: a compromised process inside this container could
mount/remount sysfs and exceed the two scoped binds. The directory binds reduce
what the service's fixed code path can touch; they are not a hard containment
boundary against a compromised process. Keep this container on a trusted
internal Docker network with no published ports, keep the code minimal, and do
not give it the Docker socket. The rw driver directory
also contains `new_id`/`remove_id`, and the root-port directory contains other
attributes; the service never writes anything except `bind`/`unbind` and
`reset_subordinate`.

If a scoped sysfs bind is rejected by your Docker or Unraid version,
`/sys:/sys:rw` works as a fallback but is even broader. Check
`GET /gpu/status`: all three `sysfs_writable` entries must be `true` before a
reset can start; `false` means that attribute is missing or not writable
(for example `xe` is not loaded, or the container bind mount is missing or
read-only) and `POST /gpu/reset` will refuse with `412 config_error` without
unbinding `xe`.

USB reset resolves the usbfs node from `/dev/srN` at call time and refuses any
device that does not belong to an optical drive — so it can never reset the
Unraid boot flash or the UPS, even though `c 189:*` is broad at the kernel
level.

If `POST /drive/N/diag` reports `EPERM` for `set_cd_speed_max` or
`start_stop_unit`, the kernel's `SG_IO` command whitelist is refusing the CDB.
Only then add `cap_add: [SYS_RAWIO]`, which is narrow: it permits raw SCSI to
the devices this container already has, nothing else.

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
