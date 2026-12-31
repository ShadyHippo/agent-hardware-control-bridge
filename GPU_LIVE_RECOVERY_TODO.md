# B580 live-recovery todo for `agent-hardware-control-bridge`

Status: **incident recovered live on 2026-12-30; sidecar v1.2.0 update
implemented, council-hardened, and simulated tests pass (87/87), not yet
committed, pushed, built, or deployed. P2 host cleanup remains open.**
This document is the implementation checklist for the sidecar, the durable record
of what actually happened, and the reference for agents operating the host.
Related files:

- Skill: `/root/.config/opencode/skills/b580-live-recovery/SKILL.md`
- Host autoheal script: `/root/Projects/agent-hardware-control-bridge/scripts/b580-autoheal.sh`
- Container-side Strata helper: `/root/Projects/strata-qwen4/serve-service-ns.sh`
- Original (now partly outdated) runbook: `/root/Projects/strata-qwen4/UNWEDGE-B580.md`

**Hard rules**

1. The Unraid host is a 24/7 externally reachable web server. Do **not** reboot
   or cold-power-cycle it while a live recovery path remains.
2. Never run a GPU reset while a model or other GPU workload is active. Stop
   workloads first; restart them only after verification.
3. The only PCI root port to touch is the B580's dedicated root port,
   `0000:00:03.1`. Never use a blanket remove/rescan on another bridge, the
   host bridge, storage, or network devices. The one deliberate global
   exception is `/sys/bus/pci/rescan` after removing that dedicated root port,
   needed for the kernel to re-enumerate it and allocate a fresh 16 GiB window.
4. Discover the B580 by PCI identity `0x8086:0xe20b` under `0000:00:03.1`.
   **Do not hardcode `0000:0a:00.0` or `0000:12:00.0`**: the BDF changes when
   the root port/subtree is removed and rescanned.
5. A 16 GiB BAR2 (Resizable BAR) is required for Intel Level Zero / Strata on
   `xe`. A bound `xe` driver with a 256 MiB BAR is **not** recovered.
6. Never expose the sidecar outside the trusted internal Docker network. It has
   no authentication; do not publish port 9000.
7. Do not restart, recreate, or add a DockerDeploy script for the privileged
   `agent-hardware-control-bridge` container as part of an agent run unless the
   user explicitly asks. The host script is the current hourly recovery path.

---

## 1. Incident record (2026-12-30)

### Trigger and wedge

- At `2026-12-30 01:03`, Hermes request `8536ed320f77` (approximately 86.5K
  prompt tokens) timed out at layer 0 (`verify: timed out at layer 0 ... (#267)`).
- Hermes had looped roughly 54 tool calls; prompt grew from about 12K to 99K
  tokens. Strata's engine died 11 times in 24 hours and stopped around 10:50.
- Host `dmesg` showed, before the failure:
  - repeated `xe 0000:0a:00.0: [drm] *ERROR* TLB invalidation fence timeout, seqno=... recv=...`
  - `Tile0: GT0: GuC PC query task state failed: -ETIME`
  - `Tile0: GT0: failed to enable GuC opt-in features: -ETIME`
  - `Tile0: GT0: reset failed (-ETIME)`
  - `CRITICAL: Xe has declared device 0000:0a:00.0 as wedged.`
  - `IOCTLs and executions are blocked. Only a rebind may clear the failure`
  - `device wedged, needs recovery`
- The kernel declared the B580 wedged. A normal driver rebind alone was not
  enough because the failed GuC/TLB state survived the driver layer.

### Failed reset, then live recovery (no host reboot)

1. **12:35** — A `reset_subordinate` attempt failed and left the GPU unbound
   in `D3cold`. `lspci` reported `Unknown header type 7f`; PCI config space was
   unreadable. The card was still on the bus, but power/state was wrong.
2. **12:51** — Root-port PM reset and bus cleanup:
   - `echo 1 > /sys/bus/pci/devices/0000:00:03.1/reset`
   - Removed stale old/new PCI tree entries and rescanned the root port bus.
   - The card re-appeared at a **new BDF**, `0000:12:00.0`, in `D0`, with
     readable config space and a **256 MiB BAR**.
3. **12:59** — An empty-bus bridge-resize rescan restored `xe` binding and DRM
   nodes (`card2`, `renderD130`), but Level Zero still failed because BAR2 was
   only 256 MiB.
4. **13:13** — Live ReBAR restoration:
   - Unbound `xe` from `0000:12:00.0` (power state `D0`).
   - Read Resizable BAR control register at config offset `0x428`:
     `00000822` (BAR index 2, size index 8 = 256 MiB).
   - Wrote `00000e22` (same low bits, size index 14 = 16 GiB).
   - Disabled GPU memory decode with `setpci -s 12:00.0 0x04.w=0000`.
   - Removed the dedicated root port:
     `echo 1 > /sys/bus/pci/devices/0000:00:03.1/remove`
   - Triggered a global PCI rescan: `echo 1 > /sys/bus/pci/rescan`.
   - The kernel re-added the root port and card with a 16 GiB prefetch window;
     BAR2 landed at `0xc00000000-0xfffffffff`, `xe` auto-bound, and DRM nodes
     were created.

### Verified end state

- `lspci`/sysfs: B580 at `0000:12:00.0`, vendor:device `8086:e20b`, bound to
  `xe`, `power_state=D0`.
- BAR2: **16 GiB** at `0xc00000000`; ReBAR control `00000e22`;
  `lspci` shows `BAR 2: current size: 16GB`, supported `256MB ... 16GB`.
- Root port `0000:00:03.1` prefetch window:
  `0xc00000000-0x10007fffff` (the switch upstream BAR0 occupies
  `0x1000000000-0x10007fffff`).
- Root-port CPU-facing link: `8.0 GT/s PCIe x8`. This is the real external
  link and is expected for this board/slot.
- GPU endpoint link: `2.5 GT/s PCIe x1`. **This is normal** for the B580's
  on-card internal PCIe switch; do not "fix" it and do not treat it as a fault.
- `xe-serve --list-devices` listed
  `Intel(R) Arc(TM) B580 Graphics | pci=0xe20b | ip=20.1.0 | arch=bmg_g21 | VRAM=11.69 GiB`.
- `xe-serve doctor`: 14 pass, 3 warn, 0 fail; large Resizable BAR 16 GiB
  detected; Level Zero sees the GPU.
- Strata loaded `qwen4-35b-a3b-ud-q5_k_xl` and answered a live request:
  `"GPU OK"`, 28 prompt tokens, 17 completion tokens, 1.379 s, 22.7 tok/s.
  No new `xe`/GuC/TLB kernel errors followed the bind or the inference.

### Known benign / misleading output

These are **not** wedge indicators:

- `xe ...: [drm] *ERROR* PCODE Mailbox failed: 1 Illegal Command` repeated at
  every bind, plus `Failed to read power limits, check GPU firmware!`.
  `xe-serve doctor` warns that power-cap telemetry is unavailable; inference
  works. Treat as cosmetic/telemetry limitation unless the user specifically
  asks to fix power telemetry.
- `Tile0: GT0: ccs2/ccs3 fused off`, `GT1: vcs*/vecs* fused off`,
  `Can't init xe mei late bind missing mei component`,
  `Cannot find any crtc or sizes` (headless server).
- `2.5 GT/s x1` endpoint link (internal switch).
- Unraid's GPU statistics widget shows `i915` and
  “Vendor command returned no data.” It only understands legacy i915/vendor
  tooling; the real driver is `xe`, and the BDF can move. It is stale and
  misleading. Do not use it to judge health.
- `/sys/kernel/debug/dri/<bdf>/wedged_mode` is a policy setting (`0/1/2`),
  **not** a wedge status bit; value `1` is normal.
- `/sys/kernel/debug/dri/<bdf>/info` shows `devid 0xe20b`; useful for identity,
  not wedge state.
- Old wedge lines remain in `dmesg` after recovery. Compare the latest wedge
  timestamp with the latest driver recovery/re-init timestamp rather than
  grepping for any historical wedge line.

---

## 2. Current topology and exact coordinates

Discovered facts as of the 2026-12-30 recovery; always re-discover live.

```text
CPU root port: 0000:00:03.1  AMD Starship/Matisse GPP Bridge (1022:1483) [pcieport]
└─ 0000:10:00.0  Intel 8086:e2ff  PCIe switch upstream port [pcieport]
   ├─ 0000:11:01.0  Intel 8086:e2f0  downstream port (GPU bus) [pcieport]
   │  └─ 0000:12:00.0  Intel 8086:e20b  Arc B580 [xe]
   │     DRM: /sys/class/drm/card2, /sys/class/drm/renderD130
   │     BAR0: 0xc0000000-0xc0ffffff (16 MiB, non-prefetchable)
   │     BAR2: 0xc00000000-0xfffffffff (16 GiB, 64-bit prefetchable)
   │     ROM:  0xc1000000-0xc11fffff
   └─ 0000:11:02.0  Intel 8086:e2f1  downstream port (audio bus) [pcieport]
      └─ 0000:13:00.0  Intel 8086:e2f7  HDMI audio [unbound; no snd_hda_intel]
```

- B580 PCI IDs: vendor `0x8086`, device `0xe20b`; class `0x030000`.
- Old BDF before the live recovery was `0000:0a:00.0`; old switch tree was
  `0000:08:00.0` / `0000:09:01.0` / `0000:09:02.0` / audio `0000:0b:00.0`.
  All of those paths are now stale/wrong; they may reappear differently after
  another rescan.
- Resizable BAR capability on the B580:
  - Extended capability header at config `0x420` (PCI_EXT_CAP_ID_REBAR = `0x15`).
  - Capability register at `0x424`: raw supported-size bitmap is shifted left
    4 bits; current card reports raw `0x7f000` (normalized `>>4` = `0x7f00`,
    bits 8..14 = 256 MiB through 16 GiB; normalized bit 14 = `0x4000`, raw
    bit 18 = `0x40000`). Sidecar validates the normalized mask; host script
    validates raw `0x40000`.
  - Control register for BAR2 at `0x428` (the card has one resizable BAR,
    `NBAR=1`, `BAR_IDX=2`). Size field is bits 12:8; 8 = 256 MiB, 14 = 16 GiB.
  - Preserve the other control bits. Observed before: `00000822`; target:
    `00000e22`.
- Root-bus prefetch aperture (from `/proc/iomem`, host): `840000000-7fffffffff`
  under `PCI Bus 0000:00`, large enough for 16 GiB. Current root-port prefetch
  window: `0xc00000000-0x10007fffff`.
- `reset_method` for the GPU endpoint is empty (`flr bus` appears in sysfs
  listing but no per-function reset is usable while bound; the card has a
  two-layer on-card switch). Standard recovery therefore resets at the root
  port (`reset_subordinate`), and the live escalation removes/re-enumerates
  the dedicated root port.
- Device/function layout after recovery: only the B580 switch, GPU, and HDMI
  audio are below `0000:00:03.1`. No other host devices live there.

---

## 3. Container / Strata state at handoff

- The container's `/dev/dri` is a **stale bind mount** whose mount source is
  `/dri//deleted`. New host DRM nodes are invisible inside the container's
  normal `/dev`. Host sysfs `/sys/class/drm` does show the current nodes.
- The container device cgroup allows the DRM char major/minor (tested
  `/root/.gpu-test-130` and `/root/.gpu-test-2`; new minors in the same major
  should be tested after the next reset). The blocker is the stale mount, not
  the cgroup for the observed minors.
- Workaround currently in place:
  - `/root/fake-dev/` contains `/null`, `/zero`, `/full`, `/random`,
    `/urandom`, `/tty`, `dri/card2`, `dri/renderD130`, and `dri/by-path`
    symlinks.
  - Strata runs inside a private user+mount namespace started with
    `unshare -Ur -m`, with `/root/fake-dev` bind-mounted over `/dev` and a
    tmpfs over `/dev/shm`. It shares the container PID namespace, so the
    existing `strata-service-8090.pid` is usable for stop/status.
  - Current PID at handoff was `975468` (check the PID file; PIDs change).
  - Service: `http://127.0.0.1:8090/v1`, model
    `qwen4-35b-a3b-ud-q5_k_xl`, 131072 context, DFlash2, Q5_K_XL, expert cache
    5.91 GiB VRAM.
- `serve-service.sh` alone starts Strata using the container's stale `/dev/dri`
  and will fail with `zeInit`. Use the namespace helper after a GPU reset:
  - `/root/Projects/strata-qwen4/serve-service-ns.sh` refreshes
    `/root/fake-dev` from live sysfs DRM nodes (so new minors after a hot
    reset work), then runs `unshare -Ur -m` + `serve-service.sh`.
  - Subcommands: `start`, `stop`, `restart`, `status`, `refresh`.
- Once the container is recreated with the proper live `/dev/dri` directory
  mount and DRM cgroup rule (see todo below), the fake-dev/namespace workaround
  should be removed and Strata can start normally.
- The sidecar source in this repo is now v1.2.0 (dynamic discovery, writable
  PCI sysfs/config, tiered `/gpu/recover`, `/gpu/unblock`). The currently
  deployed container may still be the old fixed-BDF build until it is rebuilt
  and redeployed: check `GET /capabilities` version first. If it is older than
  `1.2.0`, do **not** call its `/gpu/reset`; use the host script or manual
  recovery.

---

## 4. Sidecar gaps exposed by the incident

1. **Fixed BDF assumption is broken.** Topology changes after root-port PM
   reset, root-port remove/rescan, or bridge-window changes. The sidecar must
   discover the B580 by `8086:e20b` under the configured root port and update
   its target after every re-enumeration.
2. **Fixed sysfs bind mounts are stale after topology changes.** Compose binds
   `/sys/bus/pci/drivers/xe` and `/sys/bus/pci/devices/0000:00:03.1`. If the
   root port is removed and re-added, that source inode is deleted; a new BDF
   also has no writable path. The sidecar needs writable access to the dynamic
   PCI bus/device tree (or a host-side helper) and must not cache directory
   paths from startup.
3. **`reset_subordinate` is insufficient.** The incident proved it can fail
   `-ETIME` and leave the card unbound/D3cold with unreadable config space. A
   safe quick reset must be followed by a live power/bus re-enumeration path.
4. **16 GiB ReBAR restoration was missing.** The kernel could not grow the
   bridge window after the switch's upstream BAR was placed. Level Zero
   rejects small-BAR on `xe`. Recovery must be able to set the ReBAR control
   size to 16 GiB while unbound, clear memory decode, remove the dedicated
   root port, and rescan so a fresh 16 GiB window is allocated.
5. **No escalation policy or persistent block state.** Existing cooldown/lock
   are in memory and the fixed sequence can loop on a re-wedging GPU. The
   sidecar needs persistent attempt counters/blocked state, a manual-required
   outcome, and no automatic reset after repeated failures.
6. **No status fields for the new failure modes.** `present`/`bound` miss
   `D3cold`, unreadable config space, small BAR, BAR size, ReBAR control,
   dynamic BDF, missing DRM `/dev` nodes, config-space readability, root-port
   bridge window, and last wedge evidence.
7. **No workload coordination or service verification.** The sidecar cannot
   stop Strata/other containers itself. Callers need a clear contract and the
   hourly host script must stop/restart Strata (or configured hooks) before and
   after the hardware repair.
8. **No kernel-log wedge detection in the sidecar.** Sysfs can look healthy
   while `xe` has declared the device wedged. The host script reads `dmesg`
   and compares timestamps; decide whether the sidecar should stay sysfs-only
   or get a read-only kernel-log input. Do not mount `/dev/kmsg` casually.
9. **Unraid widget and container `/dev/dri` remain broken.** The sidecar
   update does not by itself fix metrics or the stale `/dev/dri` mount; those
   are separate container/plugin items below.

---

## 5. Todo checklist: sidecar (`agent-hardware-control-bridge`)

### P0 — correctness and safety

- [x] **Dynamic GPU discovery**
  - [x] Scan `/sys/bus/pci/devices/*` for vendor `0x8086`, device `0xe20b`
        whose real path is below the configured root port
        (`0000:00:03.1` by default).
  - [x] Verify the device's real sysfs path is under the root port, not merely
        the old BDF path. Keep the fixed root port as the sole reset boundary.
  - [x] Return `412`/`identity_mismatch` if a matching ID is found outside the
        configured root port; `/gpu/reset` refuses unreadable identity with
        `412` while `/gpu/recover` routes D3cold/unreadable config into the
        power-recovery tier.
  - [x] Keep `GPU_BDF` only as an optional *expected/pin* override; default
        empty = auto-discover. If explicitly pinned, fail closed when it does
        not match live discovery. Update `compose.example.yaml` defaults/comments.
  - [x] Test discovery across BDF change, old-tree removal, and both old/new
        switch trees.
- [x] **Dynamic sysfs paths / mounts**
  - [x] Stop relying on bind mounts of a single BDF or root-port directory for
        operations that remove/recreate them. Evaluate mounting
        `/sys/bus/pci` read-write (or `/sys` rw as a last resort) in compose;
        document that this is broader and keep the container on the trusted
        internal network only.
  - [x] Resolve current BDF/root-port paths on every request, never cache at
        startup.
  - [x] Preflight check all required attributes: unbind/bind/reset_subordinate,
        config space access, root-port `remove`, `/sys/bus/pci/rescan`,
        root-port `reset`, `setpci` or equivalent config-write capability.
  - [x] Ensure the sidecar can write extended PCI config space at `0x428` for
        the B580 (install `pciutils`/`setpci` in Dockerfile, or implement
        bounded `pread`/`pwrite` against `/sys/.../config`; never a shell on
        request input).
- [x] **Tiered live recovery**
  - [x] Tier 1 (fast): stop caller workloads required → verify root port/GPU
        identity → unbind `xe` if bound → wait for driver link clear →
        `reset_subordinate` → settle → bind `xe` → wait driver/DRM →
        verify bound, `power_state` not `D3cold`, config readable, 16 GiB BAR,
        expected vendor/device.
  - [x] Tier 2 (live re-enumeration when GPU config readable and BAR2 < 16 GiB
        or Tier 1 failed): ensure `xe` unbound; validate ReBAR extended cap;
        check supported bitmap includes 16 GiB; preserve non-size bits; disable
        memory decode; set BAR2 size index 14; verify control readback; remove
        dedicated root port (`0000:00:03.1/remove`); global rescan; wait and
        re-discover new BDF; bind `xe` if not auto-bound; verify 16 GiB BAR and
        DRM nodes.
  - [x] Tier 3 (GPU unreadable / `D3cold` / missing config): unbind any driver
        bound below root port if possible; root-port PM reset
        (`echo 1 > .../00:03.1/reset`); wait/re-discover; if still unreadable
        or missing, remove root port and global rescan, then set ReBAR if
        readable and rescan again; verify.
  - [x] Fail closed with a clear `manual_required`/`needs_power_cycle` outcome
        if root port does not return, config remains unreadable, rescan does
        not restore a 16 GiB BAR, or vendor/device doesn't match. Never loop
        the destructive sequence.
  - [x] Define exact HTTP contract for the new action/modes. Suggested:
        keep `POST /gpu/reset` as backward-compatible Tier 1 alias; add
        `POST /gpu/recover` (or extend reset with no request args) for the
        tiered path; document statuses `200`, `409 busy`,
        `412 config_error`/`identity_mismatch`/`sibling_driver`,
        `429 cooldown`, `500 reset_failed`, `504 stuck`,
        `503 manual_required`/`needs_host_reboot` semantics. No request paths
        or commands.
  - [x] Keep `sibling_driver` protection: detect any non-`pcieport` driver
        bound below the root port other than the B580 itself (currently HDMI
        audio is unbound). Either refuse with instructions or explicitly support
        safe unbind/rebind of known GPU audio; do not blindly reset other
        drivers.
- [x] **Persistent state and anti-thrash**
  - [x] Persist last attempt, failure count, last success, blocked/manual flag,
        and last BDF across container restarts (e.g. `/var/lib/agent-hardware-control-bridge/state.json`
        on a small writable volume; do not put state on `/tmp`).
  - [x] Reuse cooldown/single-flight/in-flight lock; ensure cooldown survives
        restart and covers the full tiered attempt.
  - [x] Consecutive-failure limit (e.g. 2–3) with a latched blocked state until
        an operator explicitly clears it or a manual successful recovery is
        observed.
  - [x] Audit every tier/step with timing, old/new BDF, BAR2 size, ReBAR
        before/after, and final state; never log secrets.

### P1 — status, verification, documentation

- [x] **Extend `GET /gpu/status`** with at least:
  - `bdf`, `discovered_by`, `root_port`, `under_root_port`, `present`,
    `bound`, `driver`, `power_state`
  - `config_readable`, `vendor`, `device`, `root_port_children`/sibling drivers
  - `drm_sysfs_nodes` (`card*`, `renderD*`), `drm_dev_nodes` (host-visible
    `/dev/dri` state where relevant)
  - `bar2_size_bytes`, `bar2_size_human`, `rebar_ctrl`, `rebar_supported_mask`,
    `rebar_size_index`, `rebar_supported_16g`
  - `root_port_prefetch_window`, `root_port_link_speed`/width, `endpoint_link`
    (with a note that internal x1 2.5 GT/s is normal)
  - `sysfs_writable` / `config_writable` / `rebar_writable` probes
  - `reset_in_progress`, `reset_stuck`, `reset_step`, timestamps,
    `last_reset_ago_s`, `cooldown_remaining_s`, `blocked`, `blocked_reason`,
    `consecutive_failures`
  - `wedge_evidence`: optional last new dmesg hint if provided by host; not
    implemented in v1.2.0 — the sidecar stays sysfs/PCI-only and the host
    script remains responsible for kernel-log wedge detection (§4.8).
- [x] **Update capabilities manifest** (`GET /capabilities`, schema
      `capabilities/v1`) with dynamic discovery fields, new actions/modes,
      limits, manual-required statuses, and explicit no-auth/trusted-network
      warning. Bump `VERSION`.
- [x] **Update README** with:
  - new topology/dynamic BDF behavior and why fixed BDF is gone;
  - exact tiered recovery sequence and the 16 GiB ReBAR requirement;
  - `D3cold`/unreadable config failure path;
  - persistent block/cooldown/status contract;
  - workload stop/restart caller obligation (including Strata namespace helper
    until container `/dev/dri` is fixed);
  - benign PCODE/link/x1/Unraid-widget notes;
  - security tradeoff of wider `/sys/bus/pci` access and no-auth network rule;
  - password/credential rules unchanged (none).
- [x] **Update compose.example.yaml / deployment config** with dynamic bind
      mounts, writable state volume, pciutils/config access, and comments
      warning not to pin old BDF. Do not commit a real `compose.yaml`.
- [x] **Update `smoke.sh`** only with safe read-only status/capabilities checks;
      any destructive recovery test stays simulated or explicitly supervised.
- [x] **Extend tests**:
  - [x] Update existing `tests/test_gpu_reset.py` fixtures to a dynamic discover
        model and new status fields.
  - [x] Add simulated tests for BDF change after rescan, old tree removal,
        small BAR, ReBAR control bit preservation/readback, supported-mask
        rejection, memory-decode clear, root-port PM reset path, remove/rescan
        path, D3cold/unreadable config, persistent blocked/cooldown state,
        timeout/stuck path, sibling driver refusal, and no-write on 412.
  - [x] Add a test that `POST /gpu/reset` with a body is still rejected before
        any hardware access.
  - [x] Run `python3 -m unittest discover -s tests` from repo root and report
        actual results.

### P2 — environment cleanup and observability

- [ ] **Fix container `/dev/dri` stale mount** (separate from sidecar code):
      recreate the CodeContainer with a live directory bind
      `/dev/dri:/dev/dri` (not `devices:` snapshot) and device cgroup rule
      `c 226:* rwm`; verify new `card*/renderD*` minors appear automatically
      after a hot reset. Remove the fake-dev/private-namespace workaround once
      this works.
- [ ] **Decide on hourly job ownership**: current host script
      `scripts/b580-autoheal.sh` + `/etc/b580-autoheal.conf` + cron/User
      Scripts; once sidecar supports the full tiered action, decide whether the
      hourly job should call the sidecar or remain host-side (host-side can
      read dmesg, stop/start Strata, and avoid exposing wider sysfs writes to
      the unauthenticated sidecar).
- [ ] **Unraid GPU statistics widget**: do not use it as health truth. If the
      user wants it fixed, investigate the Unraid plugin/driver support for
      `xe` and dynamic BDF separately; do not couple sidecar recovery to it.
- [ ] **Power telemetry**: PCODE `Illegal Command`/missing power limits is
      cosmetic for inference; only pursue a firmware/kernel fix if requested.
- [ ] **Version control**: review diff, run tests, update docs; do not commit,
      push, or deploy unless the user asks.

---

## 6. What the hourly host script does (current implementation)

`/root/Projects/agent-hardware-control-bridge/scripts/b580-autoheal.sh`

- Run as root **on the Unraid host** (not inside the unprivileged container).
  The host needs `bash`, `setpci`, `dmesg`, `flock`, `timeout`, and root write
  access to `/sys`.
- Read-only modes:
  - `b580-autoheal.sh status` (alias `check`) — prints current state/issues;
    never writes sysfs, never changes state, never heals.
- Healing mode:
  - `b580-autoheal.sh autoheal` (alias `heal`) — checks, and if unhealthy:
    acquires lock; respects cooldown/consecutive-failure block; stops/restarts
    configured GPU workload (default: Strata inside `codecontainer` via
    `serve-service-ns.sh`); runs safe tiered recovery; logs to
    `/var/log/b580-autoheal.log`; updates `/var/lib/b580-autoheal/state`.
  - `--quiet`: no stdout on healthy or successful heal; still logs actions
    and prints a short error to stderr on failure/manual action.
  - `--force`: bypass cooldown/blocked once (manual supervised use only).
  - `--no-restart`: suppress all automatic post-heal/pending-start attempts
    for this run (an already pending restart stays pending; a workload stopped
    by this heal is not marked pending).
  - `unblock`: clear the latched blocked/failure counters **and cooldown**
    after manual repair (takes the same `flock` as autoheal and fails if a
    check/heal is already running).
  - `WORKLOAD_STATUS_CMD` hook must exit `0` = running, `1` = confirmed
    stopped; any other exit/timeout is treated as unknown and refuses reset.
    Docker inspect/exec failures are likewise unknown, except a confirmed
    "no such container/object" inspect result. An empty `STRATA_CONTAINER`
    with no workload hooks explicitly disables workload management (status
    3 internally, no start/pending loop).
- Detection:
  - Dynamic BDF discovery under `0000:00:03.1` by `8086:e20b`; multiple
    matches or a matching ID outside the root port fail closed.
  - Checks root port present, actual PCI config identity readable, `xe` bound,
    `power_state != D3cold`, BAR2 >= 16 GiB, DRM sysfs nodes, unexpected
    sibling drivers, and kernel log for a wedge **newer than the latest
    recovery/re-init marker** (plus 3+ recent TLB fence timeouts). A missing
    host `/dev/dri` render node is reported as a **warning**, not a health
    failure (the container's stale `/dev/dri` workaround must not trigger
    hardware recovery).
  - Ignores historical wedge lines that predate a newer recovery marker. If
    `dmesg` is unavailable, `status` warns/exits 1 and autoheal will not report
    healthy, clear blocked state, or claim success after a structural heal.
- Recovery path:
  1. Stop workloads if running; abort if stop fails or workload state cannot
     be confirmed (Docker inspect/daemon failure fails closed).
  2. If root port missing: rescan; if still missing → manual/reboot.
  3. If GPU unreadable/D3cold: unbind only target `xe` if possible (refuse
     unexpected siblings) → root-port PM reset → re-discover; if the PM-reset
     write fails or the card stays unreadable, continue to remove root port +
     global rescan.
  4. If readable and 16 GiB BAR + bound `xe`: standard unbind →
     `reset_subordinate` → settle → bind → verify; if fails, escalate.
  5. If readable and unbound with 16 GiB: try bind first; otherwise escalate.
  6. Escalation: validate ReBAR extended capability dynamically (cap ID 0x15,
     BAR index 2, 16 GiB supported) before unbind; unbind only target `xe`;
     preserve non-size control bits and clear only command MSE; on remove
     failure roll back control/command; remove root port; global rescan; wait
     for new BDF; bind if needed; verify. Rollback validates the recorded BDF
     directly under the root port (sysfs + `setpci` identity) even if global
     discovery reports a stray GPU elsewhere, returns failure when the target
     is unavailable/unwritable, and callers log rollback applied vs
     unavailable/failed.
  7. Verify and restart the managed workload when a managed workload exists:
     with `WORKLOAD_START_AFTER_HEAL=1` (default), a workload stopped for the
     heal, already confirmed stopped, or carrying a pending restart is started
     after a successful heal. `WORKLOAD_START_AFTER_HEAL=0` suppresses **all**
     automatic starts, including retrying a persisted pending restart (the
     pending flag is retained until re-enabled or cleared); `--no-restart`
     suppresses starts for one invocation. A pending restart
     (`WORKLOAD_RESTART_PENDING`) is persisted and retried on the next
     heal/healthy run once auto-start is enabled. `--no-restart` never creates
     a new pending flag. Script success is structural; still check the real
     model endpoint before declaring service recovered.
- State file fields include `BOOT_ID`, `LAST_ATTEMPT_EPOCH`,
  `LAST_SUCCESS_EPOCH`, `LAST_ALERT_EPOCH`, `FAIL_COUNT`, `BLOCKED`,
  `BLOCKED_REASON`, `LAST_BDF`, `LAST_ACTION`, `WORKLOAD_RESTART_PENDING`.
  `status` prints `pending_restart=`. `LAST_ALERT_EPOCH` is **shared** across
  stderr alert classes (blocked reminder, healthy pending-start failure, etc.),
  so one timestamp can suppress reminders for up to 24 h. A host reboot changes
  `BOOT_ID` and automatically clears blocked/failure/cooldown state (pending
  workload restart is retained). State-write failures before hardware mutation
  abort the run.
- Defaults: cooldown 1800 s, max consecutive failures 3, settle 2 s,
  rescan wait 6 s, `WORKLOAD_START_AFTER_HEAL=1`, state dir
  `/var/lib/b580-autoheal`, log `/var/log/b580-autoheal.log`. Override in
  `/etc/b580-autoheal.conf` (root-owned 0600) or environment.

### Example hourly setup on Unraid

Copy to host (the script lives in the container repo; the helper script stays
inside the container and is called there by `docker exec`):

```sh
# on the Unraid host, as root
docker cp codecontainer:/root/Projects/agent-hardware-control-bridge/scripts/b580-autoheal.sh \
  /usr/local/sbin/b580-autoheal.sh
chmod 0755 /usr/local/sbin/b580-autoheal.sh
install -m 0600 /dev/null /etc/b580-autoheal.conf
# edit /etc/b580-autoheal.conf if container name/helper path differ
/usr/local/sbin/b580-autoheal.sh status
```

Example cron line (use Unraid's User Scripts hourly schedule or your persistent
root-cron mechanism; test `status` and one supervised `autoheal` first). Wrap
the whole run in an outer `timeout -k 10 900` so a hung kernel/sysfs write
cannot leave the hourly job wedged indefinitely:

```cron
0 * * * * timeout -k 10 900 /usr/local/sbin/b580-autoheal.sh autoheal --quiet
```

On success the job is silent (exit 0). On failure/manual-required it logs to
`/var/log/b580-autoheal.log` and prints one error line to stderr/exit 1;
after 3 consecutive failures it latches blocked and will not retry until
`unblock`, `--force`, or a host reboot (while blocked, the stderr reminder is
emitted at most once per day, shared with other alert classes via
`LAST_ALERT_EPOCH`; exit remains 1). A busy lock (another run still alive,
possibly stuck in an unkillable D-state sysfs write) returns exit **75** and
logs/prints an error instead of silently exiting 0. If a sysfs write is truly
wedged, even the outer timeout's `SIGKILL` cannot reap a D-state process; the
next hourly run then exits 75 so cron/User Scripts surfaces the problem for
operator/host recovery. Check with:

```sh
/usr/local/sbin/b580-autoheal.sh status
tail -50 /var/log/b580-autoheal.log
cat /var/lib/b580-autoheal/state
```

---

## 7. Manual verification checklist after any repair

Run on host unless noted:

- [ ] `lspci -Dnnk | grep -iA3 e20b` shows `xe` and correct BDF.
- [ ] `cat /sys/bus/pci/devices/$BDF/power_state` is not `D3cold`.
- [ ] `lspci -vv -s $BDF | grep -E 'Region 2|Resizable BAR|Kernel driver'`
      shows `size=16G` / `BAR 2: current size: 16GB`.
- [ ] `cat /sys/class/drm/renderD*/device/device` has `0xe20b`; host
      `/dev/dri` has the matching render node.
- [ ] Root port `0000:00:03.1` link is up (`8.0 GT/s x8` on this host); endpoint
      internal `2.5 GT/s x1` is normal.
- [ ] `dmesg` latest recovery/re-init is newer than latest wedge; no new
      `TLB invalidation fence timeout`/`declared ... wedged` during workload.
- [ ] Host `xe-serve`/Level Zero probe if available; inside the container use
      the namespace helper + `curl` model check:
      `curl -sS http://127.0.0.1:8090/v1/chat/completions ...` returns `GPU OK`.
- [ ] Strata service healthy on 8090; Hermes relay can reach it.
- [ ] Sidecar `/gpu/status` (only after sidecar update) reports discovered BDF,
      16 GiB BAR, `xe` bound, writable paths.
- [ ] `/var/log/b580-autoheal.log` shows expected actions; state shows success.

---

## 8. Rollback / fallback boundaries

- Removing `0000:00:03.1` affects only the B580 and its on-card switch/audio;
  host network, storage, and other PCI devices are not behind that root port.
- Still treat live PCI removal as risky: a console/IPMI/host-shell session and
  awareness of the reboot fallback are required for manual execution.
- If the root port fails to return after rescan, if config space remains
  unreadable after the bounded recovery attempts (strictly bounded: at most
  two power-recovery cycles plus the ReBAR re-enumeration and one retry), or
  if the card is physically dropped/AER-fatal, stop and fall back to a host
  reboot (and power cycle only if a warm reboot cannot bring the card back).
  Do not loop resets.
- A host reboot is disruptive and is a last resort, not the default recovery.
- A failed sidecar/script attempt must not leave the GPU unbound without a
  recorded manual-required state; check `power_state`, driver link, and DRM
  nodes after every failed attempt.
- Do not modify the privileged sidecar container, its host-managed deployment,
  or restart it during an agent recovery unless the user explicitly asks.
