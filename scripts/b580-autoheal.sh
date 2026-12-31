#!/usr/bin/env bash
# b580-autoheal.sh - host-side quiet check and live recovery for the Intel Arc B580.
#
# RUN THIS ON THE UNRAID HOST AS ROOT. It needs host /sys, host dmesg, setpci,
# flock and timeout. It does not run inside the unprivileged CodeContainer.
# Install on host with:
#   docker cp codecontainer:/root/Projects/agent-hardware-control-bridge/scripts/b580-autoheal.sh \
#     /usr/local/sbin/b580-autoheal.sh && chmod 0755 /usr/local/sbin/b580-autoheal.sh
#
# Why this exists (2026-12-30 incident):
#   * xe declared the B580 wedged after TLB/GuC -ETIME failures.
#   * A failed reset_subordinate left it unbound in D3cold with unreadable config.
#   * Live recovery = root-port PM reset / remove+rescan, restore 16 GiB BAR2 via
#     the PCIe Resizable BAR capability, remove the dedicated root port
#     (0000:00:03.1), global rescan, let xe bind, verify DRM/Level Zero.
#   * BDF changes after rescan: old 0000:0a:00.0 became 0000:12:00.0. Always
#     discover by 8086:e20b under the dedicated root port.
#   * 2.5 GT/s x1 on the GPU endpoint is normal (internal card switch).
#   * 16 GiB BAR2 is required for Level Zero/Strata on xe; 256 MiB is not healthy.
#
# Usage:
#   b580-autoheal.sh status            read-only check; prints state; no writes
#   b580-autoheal.sh check             alias for status
#   b580-autoheal.sh autoheal [opts]   check, then heal once if unhealthy
#   b580-autoheal.sh heal [opts]       alias for autoheal
#   b580-autoheal.sh unblock           clear blocked/failure state
#
# Options:
#   --quiet        no stdout on healthy or successful heal; stderr only on error
#   --force        bypass cooldown/blocked once (supervised manual use only)
#   --no-restart   suppress automatic post-heal/pending workload starts for
#                  this run (restart remains pending if it was already pending)
#   -h, --help     show help
#
# Defaults can be overridden in /etc/b580-autoheal.conf (root-owned, 0600)
# or the environment:
#   ROOT_PORT=0000:00:03.1
#   STATE_DIR=/var/lib/b580-autoheal
#   LOG_FILE=/var/log/b580-autoheal.log
#   COOLDOWN_SEC=1800
#   MAX_FAILURES=3
#   SETTLE_SEC=2
#   RESCAN_WAIT_SEC=6
#   DEV_DRI_DIR=/dev/dri
#   STRATA_CONTAINER=codecontainer
#   STRATA_HELPER=/root/Projects/strata-qwen4/serve-service-ns.sh
#   WORKLOAD_STATUS_CMD=...   optional hook (exit 0 = running, 1 = stopped;
#                             anything else/timeout is unknown/fail-closed)
#   WORKLOAD_STOP_CMD=...     optional hook (full shell command)
#   WORKLOAD_START_CMD=...    optional hook (full shell command)
#   WORKLOAD_START_AFTER_HEAL=1  automatically start a stopped managed
#                             workload and any pending restart after heal;
#                             set 0 to suppress all automatic starts (a pending
#                             restart stays pending until re-enabled or cleared)
#
# State:  $STATE_DIR/state  (BOOT_ID, LAST_ATTEMPT_EPOCH, LAST_SUCCESS_EPOCH,
#                             LAST_ALERT_EPOCH, FAIL_COUNT, BLOCKED,
#                             BLOCKED_REASON, LAST_BDF, LAST_ACTION,
#                             WORKLOAD_RESTART_PENDING)
# Log:    $LOG_FILE (only actions/issues, not healthy hourly checks)
# Lock:   $STATE_DIR/lock (flock; a busy lock is a visible error, not silent)
#
# Exit codes:
#   status:   0 healthy, 1 issue found, 2 usage/config error
#   autoheal: 0 healthy or healed, 1 manual action needed/failure,
#             2 config error, 75 lock busy (another run/possibly wedged write)
set -u
umask 022
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

CONFIG_FILE="${B580_CONFIG_FILE:-/etc/b580-autoheal.conf}"
if [ -r "$CONFIG_FILE" ]; then
  # shellcheck disable=SC1090
  . "$CONFIG_FILE"
fi

ROOT_PORT="${ROOT_PORT:-0000:00:03.1}"
GPU_VENDOR="${GPU_VENDOR:-0x8086}"
GPU_DEVICE="${GPU_DEVICE:-0xe20b}"
SYSFS="${SYSFS:-/sys}"
DEV_DRI_DIR="${DEV_DRI_DIR:-/dev/dri}"
STATE_DIR="${STATE_DIR:-/var/lib/b580-autoheal}"
LOG_FILE="${LOG_FILE:-/var/log/b580-autoheal.log}"
LOCK_FILE="${LOCK_FILE:-$STATE_DIR/lock}"
STATE_FILE="$STATE_DIR/state"
COOLDOWN_SEC="${COOLDOWN_SEC:-1800}"
MAX_FAILURES="${MAX_FAILURES:-3}"
SETTLE_SEC="${SETTLE_SEC:-2}"
RESCAN_WAIT_SEC="${RESCAN_WAIT_SEC:-6}"
EXPECTED_BAR2_BYTES=$((16 * 1024 * 1024 * 1024))
REBAR_BAR2_SIZE_INDEX=14
# Raw PCI_REBAR_CAP register bitmap is shifted left 4 bits vs 1MiB size index.
REBAR_BAR2_BIT=$((1 << (REBAR_BAR2_SIZE_INDEX + 4)))
# Empty STRATA_CONTAINER (with no workload hooks) disables workload management.
STRATA_CONTAINER="${STRATA_CONTAINER-codecontainer}"
STRATA_HELPER="${STRATA_HELPER:-/root/Projects/strata-qwen4/serve-service-ns.sh}"
WORKLOAD_STATUS_CMD="${WORKLOAD_STATUS_CMD:-}"
WORKLOAD_STOP_CMD="${WORKLOAD_STOP_CMD:-}"
WORKLOAD_START_CMD="${WORKLOAD_START_CMD:-}"
# After a successful heal, start the managed workload if it was stopped (or
# had died because of the wedge) unless disabled or --no-restart is given.
# Setting WORKLOAD_START_AFTER_HEAL=0 also suppresses retrying an already
# persisted WORKLOAD_RESTART_PENDING flag (the flag stays pending).
WORKLOAD_START_AFTER_HEAL="${WORKLOAD_START_AFTER_HEAL:-1}"

MODE="status"
QUIET=0
FORCE=0
NO_RESTART=0

# Runtime globals populated by find_gpu/check_health.
ROOT_PATH=""
ROOT_PRESENT=0
GPU_BDF=""
GPU_PATH=""
GPU_DRIVER="none"
GPU_POWER="unknown"
GPU_CONFIG_OK=0
GPU_CARDS=()
GPU_RENDERS=()
GPU_DEVDIR_REAL=""
BAR2_BYTES=0
DMESG_OK=0
DMESG_HARD_COUNT=0
DMESG_WEDGE_TS=0
DMESG_REC_TS=0
DMESG_TLB_RECENT=0
ISSUES=()
ISSUE_STR=""
WARNINGS=()
GPU_SIBLINGS=()
GPU_DISCOVERY_ERROR=""
REBAR_ACTIVE=0
REBAR_BDF=""
REBAR_CTRL_OFFSET=""
REBAR_OLD_CTRL=""
REBAR_OLD_CMD=""

# Persistent state (loaded from STATE_FILE).
S_BOOT_ID=""
S_LAST_CHECK_EPOCH=0
S_LAST_ATTEMPT_EPOCH=0
S_LAST_SUCCESS_EPOCH=0
# Shared across stderr alert classes (blocked reminder, healthy pending-start
# failure, etc.); at most one such alert per 24 h unless a heal failure resets it.
S_LAST_ALERT_EPOCH=0
S_FAIL_COUNT=0
S_BLOCKED=0
S_BLOCKED_REASON=""
S_LAST_BDF=""
S_LAST_ACTION=""
S_WORKLOAD_RESTART_PENDING=0

usage() {
  sed -n '2,/^set -u$/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
}

log_file() {
  mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
  if [ -f "$LOG_FILE" ]; then
    local sz
    sz=$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)
    if [ "${sz:-0}" -gt 2097152 ]; then
      mv -f "$LOG_FILE" "$LOG_FILE.1" 2>/dev/null || true
    fi
  fi
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$LOG_FILE" 2>/dev/null || true
}

say() {
  [ "$QUIET" = 1 ] || printf '%s\n' "$*"
}

act() {
  log_file "$*"
  say "$*"
}

fail_msg() {
  log_file "ERROR: $*"
  printf 'b580-autoheal: %s\n' "$*" >&2
}

read_attr() {
  local path=$1
  [ -r "$path" ] || return 1
  tr -d '\r\n' < "$path" 2>/dev/null || return 1
}

boot_id() {
  cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown
}

load_state() {
  [ -r "$STATE_FILE" ] || return 0
  local line key val
  while IFS= read -r line || [ -n "$line" ]; do
    [ -n "$line" ] || continue
    key=${line%%=*}
    val=${line#*=}
    case "$key" in
      BOOT_ID) S_BOOT_ID=$val ;;
      LAST_CHECK_EPOCH) S_LAST_CHECK_EPOCH=${val:-0} ;;
      LAST_ATTEMPT_EPOCH) S_LAST_ATTEMPT_EPOCH=${val:-0} ;;
      LAST_SUCCESS_EPOCH) S_LAST_SUCCESS_EPOCH=${val:-0} ;;
      LAST_ALERT_EPOCH) S_LAST_ALERT_EPOCH=${val:-0} ;;
      FAIL_COUNT) S_FAIL_COUNT=${val:-0} ;;
      BLOCKED) S_BLOCKED=${val:-0} ;;
      BLOCKED_REASON) S_BLOCKED_REASON=$val ;;
      LAST_BDF) S_LAST_BDF=$val ;;
      LAST_ACTION) S_LAST_ACTION=$val ;;
      WORKLOAD_RESTART_PENDING) S_WORKLOAD_RESTART_PENDING=${val:-0} ;;
    esac
  done < "$STATE_FILE"
}

sanitize_state_val() {
  printf '%s' "$1" | tr '\n\r' '  ' | sed 's/[[:space:]]\+$//'
}

persist_state() {
  if save_state; then
    return 0
  fi
  fail_msg "could not persist state in $STATE_DIR"
  return 1
}

save_state() {
  mkdir -p "$STATE_DIR" || return 1
  chmod 700 "$STATE_DIR" 2>/dev/null || true
  local tmp="$STATE_FILE.tmp.$$"
  {
    printf 'BOOT_ID=%s\n' "$(sanitize_state_val "${S_BOOT_ID:-$(boot_id)}")"
    printf 'LAST_CHECK_EPOCH=%s\n' "${S_LAST_CHECK_EPOCH:-0}"
    printf 'LAST_ATTEMPT_EPOCH=%s\n' "${S_LAST_ATTEMPT_EPOCH:-0}"
    printf 'LAST_SUCCESS_EPOCH=%s\n' "${S_LAST_SUCCESS_EPOCH:-0}"
    printf 'LAST_ALERT_EPOCH=%s\n' "${S_LAST_ALERT_EPOCH:-0}"
    printf 'FAIL_COUNT=%s\n' "${S_FAIL_COUNT:-0}"
    printf 'BLOCKED=%s\n' "${S_BLOCKED:-0}"
    printf 'BLOCKED_REASON=%s\n' "$(sanitize_state_val "${S_BLOCKED_REASON:-}")"
    printf 'LAST_BDF=%s\n' "$(sanitize_state_val "${S_LAST_BDF:-}")"
    printf 'LAST_ACTION=%s\n' "$(sanitize_state_val "${S_LAST_ACTION:-}")"
    printf 'WORKLOAD_RESTART_PENDING=%s\n' "${S_WORKLOAD_RESTART_PENDING:-0}"
  } > "$tmp" || return 1
  chmod 600 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$STATE_FILE" || return 1
}

check_boot_change() {
  local cur
  cur=$(boot_id)
  if [ -n "$S_BOOT_ID" ] && [ "$S_BOOT_ID" != "$cur" ]; then
    S_BOOT_ID=$cur
    S_LAST_ATTEMPT_EPOCH=0
    S_LAST_SUCCESS_EPOCH=0
    S_LAST_ALERT_EPOCH=0
    S_FAIL_COUNT=0
    S_BLOCKED=0
    S_BLOCKED_REASON=""
    S_LAST_ACTION="boot_reset"
  elif [ -z "$S_BOOT_ID" ]; then
    S_BOOT_ID=$cur
  fi
}

find_gpu() {
  ROOT_PATH="$SYSFS/bus/pci/devices/$ROOT_PORT"
  if [ -e "$ROOT_PATH" ]; then ROOT_PRESENT=1; else ROOT_PRESENT=0; fi
  GPU_BDF=""
  GPU_PATH=""
  GPU_DISCOVERY_ERROR=""
  local root_real="" pci_dir="$SYSFS/bus/pci/devices"
  local d p v dev inside=0 outside="" entries=0
  if [ ! -d "$pci_dir" ] || [ ! -r "$pci_dir" ] || [ ! -x "$pci_dir" ]; then
    GPU_DISCOVERY_ERROR="pci_devices_unreadable:$pci_dir"
    return 0
  fi
  if [ "$ROOT_PRESENT" -eq 1 ]; then
    root_real=$(readlink -f "$ROOT_PATH" 2>/dev/null || true)
    if [ -z "$root_real" ] || [ ! -d "$root_real" ]; then
      GPU_DISCOVERY_ERROR="root_port_unresolvable:$ROOT_PORT"
      return 0
    fi
  fi
  for d in "$pci_dir"/*; do
    [ -e "$d" ] || continue
    entries=$((entries + 1))
    [ -r "$d/vendor" ] && [ -r "$d/device" ] || continue
    v=$(read_attr "$d/vendor" || true)
    dev=$(read_attr "$d/device" || true)
    [ "$v" = "$GPU_VENDOR" ] && [ "$dev" = "$GPU_DEVICE" ] || continue
    p=$(readlink -f "$d" 2>/dev/null || true)
    if [ "$ROOT_PRESENT" -eq 1 ] && [ -n "$p" ]; then
      case "$p" in
        "$root_real"/*)
          inside=$((inside + 1))
          if [ "$inside" -eq 1 ]; then
            GPU_BDF=${d##*/}
            GPU_PATH=$d
          fi
          ;;
        *) outside="${outside}${outside:+ }${d##*/}" ;;
      esac
    else
      outside="${outside}${outside:+ }${d##*/}"
    fi
  done
  if [ "$entries" -eq 0 ]; then
    GPU_DISCOVERY_ERROR="no_pci_devices_listed:$pci_dir"
    return 0
  fi
  if [ -n "$outside" ]; then
    GPU_DISCOVERY_ERROR="gpu_outside_root_port:$outside"
  fi
  if [ "$inside" -gt 1 ]; then
    GPU_BDF=""
    GPU_PATH=""
    GPU_DISCOVERY_ERROR="multiple_gpu_matches_under_root_port:$inside"
  fi
}

collect_drm_nodes() {
  GPU_CARDS=()
  GPU_RENDERS=()
  GPU_DEVDIR_REAL=""
  [ -n "$GPU_PATH" ] || return 0
  GPU_DEVDIR_REAL=$(readlink -f "$GPU_PATH" 2>/dev/null || true)
  [ -n "$GPU_DEVDIR_REAL" ] || return 0
  local p base target
  for p in "$SYSFS"/class/drm/card[0-9]*; do
    [ -e "$p" ] || continue
    [ -e "$p/device" ] || continue
    base=${p##*/}
    [[ "$base" =~ ^card[0-9]+$ ]] || continue
    target=$(readlink -f "$p/device" 2>/dev/null || true)
    [ "$target" = "$GPU_DEVDIR_REAL" ] || continue
    GPU_CARDS+=("$base")
  done
  for p in "$SYSFS"/class/drm/renderD*; do
    [ -e "$p" ] || continue
    [ -e "$p/device" ] || continue
    base=${p##*/}
    target=$(readlink -f "$p/device" 2>/dev/null || true)
    [ "$target" = "$GPU_DEVDIR_REAL" ] || continue
    GPU_RENDERS+=("$base")
  done
}

bar2_size_bytes() {
  [ -n "$GPU_PATH" ] && [ -r "$GPU_PATH/resource" ] || return 1
  local line s e
  line=$(sed -n '3p' "$GPU_PATH/resource" 2>/dev/null) || return 1
  set -- $line
  s=${1:-}
  e=${2:-}
  [ -n "$s" ] && [ -n "$e" ] || return 1
  case "$s$e" in
    *[!0-9a-fA-Fx]*) return 1 ;;
  esac
  if [ "$s" = "0x0000000000000000" ] || [ "$s" = "0x0" ]; then
    echo 0
    return 0
  fi
  local size=$(( e - s + 1 ))
  if [ "$size" -gt 0 ]; then echo "$size"; else echo 0; fi
}

fmt_bytes() {
  local b=${1:-0}
  if [ "$b" -ge 1073741824 ]; then
    echo "$((b / 1073741824))GiB"
  elif [ "$b" -ge 1048576 ]; then
    echo "$((b / 1048576))MiB"
  else
    echo "${b}B"
  fi
}

gpu_sysfs_identity() {
  [ -z "$GPU_DISCOVERY_ERROR" ] || return 1
  [ -n "$GPU_PATH" ] && [ -d "$GPU_PATH" ] || return 1
  local v dev
  v=$(read_attr "$GPU_PATH/vendor" || true)
  dev=$(read_attr "$GPU_PATH/device" || true)
  [ "$v" = "$GPU_VENDOR" ] && [ "$dev" = "$GPU_DEVICE" ]
}

pci_read_reg_bdf() { # bdf offset suffix max_hex_digits
  local bdf=$1 off=$2 suffix=$3 maxlen=$4 short fmt out
  [ -n "$bdf" ] || return 1
  command -v setpci >/dev/null 2>&1 || return 1
  short=${bdf#0000:}
  fmt=$(printf '0x%x.%s' "$off" "$suffix")
  out=$(sysfs_cmd_timeout 5 setpci -s "$short" "$fmt" 2>/dev/null) || return 1
  out=$(printf '%s' "$out" | tr -d ' \t\r\n' | tr 'A-F' 'a-f')
  out=${out#0x}; out=${out#0X}
  case "$out" in ""|*[!0-9a-f]*) return 1 ;; esac
  [ "${#out}" -le "$maxlen" ] || return 1
  printf '%s' "$out"
}

pci_read_reg() { # offset suffix max_hex_digits
  pci_read_reg_bdf "$GPU_BDF" "$@"
}

gpu_config_identity() {
  gpu_sysfs_identity || return 1
  local id
  id=$(pci_read_reg 0x00 l 8) || return 1
  [ "${#id}" -eq 8 ] || return 1
  # setpci prints config dword 0x00 as device<<16 | vendor.
  [ "${id%????}" = "${GPU_DEVICE#0x}" ] &&
    [ "${id#????}" = "${GPU_VENDOR#0x}" ]
}

gpu_bdf_direct_identity() { # bdf
  local bdf=$1 devdir v dev id
  case "$bdf" in
    [0-9a-f][0-9a-f][0-9a-f][0-9a-f]:[0-9a-f][0-9a-f]:[0-9a-f][0-9a-f].[0-7]) ;;
    *) return 1 ;;
  esac
  devdir="$SYSFS/bus/pci/devices/$bdf"
  [ -d "$devdir" ] || return 1
  v=$(read_attr "$devdir/vendor" || true)
  dev=$(read_attr "$devdir/device" || true)
  [ "$v" = "$GPU_VENDOR" ] && [ "$dev" = "$GPU_DEVICE" ] || return 1
  id=$(pci_read_reg_bdf "$bdf" 0x00 l 8) || return 1
  [ "${#id}" -eq 8 ] || return 1
  [ "${id%????}" = "${GPU_DEVICE#0x}" ] &&
    [ "${id#????}" = "${GPU_VENDOR#0x}" ]
}

gpu_readable() {
  gpu_sysfs_identity || return 1
  local ps
  ps=$(read_attr "$GPU_PATH/power_state" || echo unknown)
  [ "$ps" != "D3cold" ] || return 1
  gpu_config_identity
}

# Analyze dmesg: a wedge is current only if its timestamp is newer than the
# latest recovery/init marker (old wedge lines persist in the ring buffer).
analyze_dmesg() {
  DMESG_OK=0
  DMESG_HARD_COUNT=0
  DMESG_WEDGE_TS=0
  DMESG_REC_TS=0
  DMESG_TLB_RECENT=0
  command -v dmesg >/dev/null 2>&1 || return 0
  local raw out
  if command -v timeout >/dev/null 2>&1; then
    raw=$(timeout 10 dmesg 2>/dev/null) || return 0
  else
    raw=$(dmesg 2>/dev/null) || return 0
  fi
  [ -n "$raw" ] || return 0
  out=$(printf '%s\n' "$raw" | awk '
    /^\[[[:space:]]*[0-9]+\.[0-9]+\]/ {
      line=$0
      sub(/^\[[[:space:]]*/, "", line)
      ts=line
      sub(/\].*$/, "", ts)
      rest=line
      sub(/^\][[:space:]]*/, "", rest)
      t=ts+0
      if (rest ~ /CRITICAL: Xe has declared device .* as wedged/ ||
          rest ~ /device wedged, needs recovery/ ||
          rest ~ /reset failed \(-ETIME\)/ ||
          rest ~ /GuC PC query task state failed: -ETIME/ ||
          rest ~ /failed to enable GuC opt-in features: -ETIME/) {
        hard++
        if (t > wedge) wedge=t
      } else if (rest ~ /TLB invalidation fence timeout/) {
        tlb[++ntlb]=t
      }
      if (rest ~ /Initialized xe .* for 0000:/ ||
          rest ~ /xe 0000:[0-9a-fA-F.]+: enabling device/ ||
          rest ~ /Found battlemage .*device ID e20b/ ||
          rest ~ /Finished loading DMC firmware/) {
        if (t > rec) rec=t
      }
    }
    END {
      recent=0
      for (i=1; i<=ntlb; i++) if (tlb[i] > rec) recent++
      printf "hard=%d\nwedge_ts=%.6f\nrec_ts=%.6f\ntlb_recent=%d\n", hard+0, wedge+0, rec+0, recent+0
    }
  ' 2>/dev/null) || return 0
  [ -n "$out" ] || return 0
  DMESG_OK=1
  local line k v
  while IFS= read -r line; do
    k=${line%%=*}
    v=${line#*=}
    case "$k" in
      hard) DMESG_HARD_COUNT=${v:-0} ;;
      wedge_ts) DMESG_WEDGE_TS=${v:-0} ;;
      rec_ts) DMESG_REC_TS=${v:-0} ;;
      tlb_recent) DMESG_TLB_RECENT=${v:-0} ;;
    esac
  done <<EOF
$out
EOF
}

check_health() {
  ISSUES=()
  WARNINGS=()
  ISSUE_STR=""
  find_gpu
  collect_drm_nodes
  analyze_dmesg

  GPU_DRIVER="none"
  GPU_POWER="unknown"
  GPU_CONFIG_OK=0
  BAR2_BYTES=0
  GPU_SIBLINGS=()

  if [ "$ROOT_PRESENT" -ne 1 ]; then
    ISSUES+=("root_port_missing")
  fi
  if [ -n "$GPU_DISCOVERY_ERROR" ]; then
    ISSUES+=("$GPU_DISCOVERY_ERROR")
  fi
  if [ -z "$GPU_BDF" ] || [ -z "$GPU_PATH" ]; then
    ISSUES+=("gpu_missing_under_root_port")
  else
    if [ -L "$GPU_PATH/driver" ]; then
      GPU_DRIVER=$(basename "$(readlink "$GPU_PATH/driver" 2>/dev/null || echo none)")
    fi
    [ "$GPU_DRIVER" = "xe" ] || ISSUES+=("driver_${GPU_DRIVER}")
    GPU_POWER=$(read_attr "$GPU_PATH/power_state" || echo unknown)
    [ "$GPU_POWER" = "D3cold" ] && ISSUES+=("power_D3cold")
    if gpu_sysfs_identity; then
      if [ "$GPU_POWER" = "D3cold" ] || ! gpu_config_identity; then
        ISSUES+=("config_unreadable")
      else
        GPU_CONFIG_OK=1
      fi
    elif [ -z "$GPU_DISCOVERY_ERROR" ]; then
      ISSUES+=("identity_or_config_unreadable")
    fi
    if [ "$GPU_CONFIG_OK" -eq 1 ]; then
      BAR2_BYTES=$(bar2_size_bytes || echo 0)
      if [ "$BAR2_BYTES" -lt "$EXPECTED_BAR2_BYTES" ]; then
        ISSUES+=("small_bar2:$(fmt_bytes "$BAR2_BYTES")")
      fi
    fi
    if [ "$GPU_DRIVER" = "xe" ]; then
      if [ "${#GPU_RENDERS[@]}" -eq 0 ]; then
        ISSUES+=("missing_render_sysfs_node")
      else
        local r
        for r in "${GPU_RENDERS[@]}"; do
          [ -c "$DEV_DRI_DIR/$r" ] || \
            WARNINGS+=("missing_dev_node:$DEV_DRI_DIR/$r")
        done
      fi
    fi
  fi

  local sibling
  while IFS= read -r sibling; do
    [ -n "$sibling" ] || continue
    GPU_SIBLINGS+=("$sibling")
    ISSUES+=("sibling_driver:$sibling")
  done < <(sibling_blockers)

  if [ "$DMESG_OK" -eq 1 ]; then
    if [ "$DMESG_HARD_COUNT" -gt 0 ] && awk -v "w=$DMESG_WEDGE_TS" -v "r=$DMESG_REC_TS" 'BEGIN{exit !(w > r)}'; then
      ISSUES+=("xe_wedged_in_dmesg")
    fi
    if [ "$DMESG_TLB_RECENT" -ge 3 ]; then
      ISSUES+=("tlb_timeout_burst:${DMESG_TLB_RECENT}")
    fi
  else
    WARNINGS+=("dmesg_unavailable")
  fi

  local IFS=' '
  ISSUE_STR="${ISSUES[*]:-healthy}"
}

print_status() {
  local cards="none" renders="none" render_nodes="none" tlb="unknown"
  if [ "${#GPU_CARDS[@]}" -gt 0 ]; then cards="${GPU_CARDS[*]}"; fi
  if [ "${#GPU_RENDERS[@]}" -gt 0 ]; then renders="${GPU_RENDERS[*]}"; fi
  if [ "${#GPU_RENDERS[@]}" -gt 0 ]; then
    local r out=""
    for r in "${GPU_RENDERS[@]}"; do
      if [ -c "$DEV_DRI_DIR/$r" ]; then out+="${DEV_DRI_DIR}/$r "; else out+="MISSING:${DEV_DRI_DIR}/$r "; fi
    done
    render_nodes=${out% }
  fi
  if [ "$DMESG_OK" -eq 1 ]; then tlb="$DMESG_TLB_RECENT"; fi
  local verdict="HEALTHY"
  [ "${#ISSUES[@]}" -eq 0 ] || verdict="ISSUE"
  [ "${#ISSUES[@]}" -eq 0 ] && [ "${#WARNINGS[@]}" -gt 0 ] && verdict="WARN"
  printf 'B580 autoheal status: %s\n' "$verdict"
  printf '  root_port=%s present=%s\n' "$ROOT_PORT" "$ROOT_PRESENT"
  if [ -n "$GPU_BDF" ]; then
    printf '  gpu=%s vendor=%s device=%s config_readable=%s driver=%s power=%s\n' \
      "$GPU_BDF" "$GPU_VENDOR" "$GPU_DEVICE" "$GPU_CONFIG_OK" "$GPU_DRIVER" "$GPU_POWER"
    printf '  bar2=%s (%s) drm_sysfs_cards=%s drm_sysfs_renders=%s\n' \
      "$(fmt_bytes "$BAR2_BYTES")" "$BAR2_BYTES" "$cards" "$renders"
    printf '  dev_dri_nodes=%s\n' "$render_nodes"
  else
    printf '  gpu=not-found-under-root-port\n'
  fi
  printf '  dmesg_ok=%s hard_wedge_markers=%s latest_wedge_ts=%s latest_recovery_ts=%s recent_tlb=%s\n' \
    "$DMESG_OK" "$DMESG_HARD_COUNT" "$DMESG_WEDGE_TS" "$DMESG_REC_TS" "$tlb"
  printf '  issues=%s\n' "$ISSUE_STR"
  if [ "${#WARNINGS[@]}" -gt 0 ]; then
    local IFS=' '
    printf '  warnings=%s\n' "${WARNINGS[*]}"
  fi
  printf '  state: blocked=%s failures=%s last_attempt=%s last_success=%s last_bdf=%s pending_restart=%s last_action=%s\n' \
    "$S_BLOCKED" "$S_FAIL_COUNT" "$S_LAST_ATTEMPT_EPOCH" "$S_LAST_SUCCESS_EPOCH" "$S_LAST_BDF" "${S_WORKLOAD_RESTART_PENDING:-0}" "${S_LAST_ACTION:-none}"
}

sysfs_write() { # path value timeout_sec
  local path=$1 val=$2 to=${3:-30}
  if command -v timeout >/dev/null 2>&1; then
    timeout -k 2 "$to" sh -c 'printf "%s\n" "$1" > "$2"' sh "$val" "$path"
  else
    sh -c 'printf "%s\n" "$1" > "$2"' sh "$val" "$path"
  fi
}

devices_below_root() {
  local root_real d p
  root_real=$(readlink -f "$ROOT_PATH" 2>/dev/null || true)
  [ -n "$root_real" ] || return 0
  for d in "$SYSFS"/bus/pci/devices/*; do
    [ -e "$d" ] || continue
    p=$(readlink -f "$d" 2>/dev/null || true)
    case "$p" in
      "$root_real"/*) printf '%s\n' "$d" ;;
    esac
  done
}

sibling_blockers() {
  local d p drv bdf gpu_real=""
  [ "$ROOT_PRESENT" -eq 1 ] || return 0
  if [ -n "$GPU_PATH" ]; then
    gpu_real=$(readlink -f "$GPU_PATH" 2>/dev/null || true)
  fi
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    [ -L "$d/driver" ] || continue
    drv=$(basename "$(readlink "$d/driver" 2>/dev/null || echo unknown)")
    [ "$drv" = "pcieport" ] && continue
    bdf=${d##*/}
    p=$(readlink -f "$d" 2>/dev/null || true)
    if [ "$drv" = "xe" ] && { [ -z "$gpu_real" ] || [ "$p" = "$gpu_real" ]; }; then
      continue
    fi
    printf '%s:%s\n' "$bdf" "$drv"
  done < <(devices_below_root)
}

unbind_all_below_root() {
  local d bdf drv drvdir target_real="" ok=0
  local -a candidates=()
  if [ -n "$GPU_DISCOVERY_ERROR" ]; then
    log_file "unbind: refusing due to discovery error: $GPU_DISCOVERY_ERROR"
    return 1
  fi
  if [ -n "$GPU_PATH" ]; then
    target_real=$(readlink -f "$GPU_PATH" 2>/dev/null || true)
  fi
  # Validate first: only the target B580 bound to xe may be unbound. Refuse
  # unexpected sibling drivers before writing anything.
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    [ -L "$d/driver" ] || continue
    drv=$(basename "$(readlink "$d/driver" 2>/dev/null || echo unknown)")
    [ "$drv" = "pcieport" ] && continue
    bdf=${d##*/}
    if [ "$drv" = "xe" ]; then
      if [ -n "$target_real" ]; then
        local real
        real=$(readlink -f "$d" 2>/dev/null || true)
        if [ "$real" != "$target_real" ]; then
          log_file "unbind: refusing unexpected sibling $bdf bound to $drv"
          return 1
        fi
      fi
      candidates+=("$d")
    else
      log_file "unbind: refusing unexpected sibling $bdf bound to $drv"
      return 1
    fi
  done < <(devices_below_root)

  for d in "${candidates[@]}"; do
    bdf=${d##*/}
    drv=xe
    drvdir="$SYSFS/bus/pci/drivers/xe"
    if [ ! -e "$drvdir/unbind" ]; then
      log_file "unbind: missing $drvdir/unbind for $bdf ($drv)"
      ok=1
      continue
    fi
    log_file "unbind: $bdf from $drv"
    if ! sysfs_write "$drvdir/unbind" "$bdf" 30; then
      log_file "unbind: write timed out/failed for $bdf from $drv"
      ok=1
      continue
    fi
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      [ -L "$d/driver" ] || break
      sleep 0.5
    done
    if [ -L "$d/driver" ]; then
      log_file "unbind: $bdf still bound to $drv"
      ok=1
    fi
  done
  return "$ok"
}

ensure_xe_dir() {
  [ -d "$SYSFS/bus/pci/drivers/xe" ] && return 0
  if command -v modprobe >/dev/null 2>&1; then
    modprobe xe 2>/dev/null || true
    sleep 1
  fi
  [ -d "$SYSFS/bus/pci/drivers/xe" ]
}

bind_xe() {
  find_gpu
  if [ -n "$GPU_DISCOVERY_ERROR" ]; then
    log_file "bind: refusing due to discovery error: $GPU_DISCOVERY_ERROR"
    return 1
  fi
  if [ -z "$GPU_BDF" ] || [ -z "$GPU_PATH" ]; then
    log_file "bind: no B580 under $ROOT_PORT"
    return 1
  fi
  local cur
  if [ -L "$GPU_PATH/driver" ]; then
    cur=$(basename "$(readlink "$GPU_PATH/driver" 2>/dev/null || echo none)")
    [ "$cur" = "xe" ] && return 0
    log_file "bind: $GPU_BDF already bound to $cur, not xe"
    return 1
  fi
  ensure_xe_dir || { log_file "bind: xe driver directory missing and modprobe failed"; return 1; }
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if [ -L "$GPU_PATH/driver" ]; then
      cur=$(basename "$(readlink "$GPU_PATH/driver" 2>/dev/null || echo none)")
      [ "$cur" = "xe" ] && return 0
      log_file "bind: $GPU_BDF bound to $cur, not xe"
      return 1
    fi
    if sysfs_write "$SYSFS/bus/pci/drivers/xe/bind" "$GPU_BDF" 20; then
      break
    fi
    sleep 0.5
  done
  for _ in $(seq 1 20); do
    if [ -L "$GPU_PATH/driver" ]; then
      cur=$(basename "$(readlink "$GPU_PATH/driver" 2>/dev/null || echo none)")
      [ "$cur" = "xe" ] && return 0
    fi
    sleep 0.5
  done
  log_file "bind: $GPU_BDF did not bind to xe within 10s"
  return 1
}

rebar_find_bar2() {
  command -v setpci >/dev/null 2>&1 || { log_file "rebar: setpci not installed"; return 1; }
  gpu_readable || { log_file "rebar: GPU config unreadable"; return 1; }
  local pos=256 seen="" hdr cap nxt ctrl_hex ctrl0 nbars i entry cap_hex ctrl bar
  for _ in $(seq 1 64); do
    case " $seen " in *" $pos "*) break ;; esac
    seen="$seen $pos"
    [ "$pos" -ge 256 ] && [ "$pos" -le $((0x1000 - 4)) ] || break
    hdr=$(pci_read_reg "$pos" l 8) || return 1
    hdr=$((16#$hdr))
    cap=$((hdr & 0xffff))
    nxt=$(((hdr >> 20) & 0xfff))
    if [ "$cap" -eq 21 ]; then
      ctrl_hex=$(pci_read_reg $((pos + 8)) l 8) || return 1
      ctrl0=$((16#$ctrl_hex))
      nbars=$(((ctrl0 >> 5) & 0x7))
      i=0
      while [ "$i" -lt "$nbars" ]; do
        entry=$((pos + i * 8))
        cap_hex=$(pci_read_reg $((entry + 4)) l 8) || return 1
        ctrl_hex=$(pci_read_reg $((entry + 8)) l 8) || return 1
        cap=$((16#$cap_hex))
        ctrl=$((16#$ctrl_hex))
        bar=$((ctrl & 7))
        if [ "$bar" -eq 2 ]; then
          REBAR_CTRL_OFFSET=$((entry + 8))
          REBAR_CAP=$cap
          REBAR_CTRL=$ctrl
          return 0
        fi
        i=$((i + 1))
      done
      log_file "rebar: ReBAR capability found but no BAR2 entry"
      return 1
    fi
    [ "$nxt" -ne 0 ] || break
    pos=$nxt
  done
  log_file "rebar: ReBAR extended capability for BAR2 not found"
  return 1
}

validate_rebar_16g() {
  rebar_find_bar2 || return 1
  if [ $((REBAR_CAP & REBAR_BAR2_BIT)) -eq 0 ]; then
    log_file "rebar: hardware does not advertise 16GiB (raw cap=$(printf '%08x' "$REBAR_CAP")); refusing"
    return 1
  fi
  return 0
}

rollback_rebar_16g() {
  [ "$REBAR_ACTIVE" -eq 1 ] || return 0
  REBAR_ACTIVE=0
  local want_bdf=$REBAR_BDF root_real dev_real short ctrl_off rc=0
  [ -n "$want_bdf" ] && [ -n "${REBAR_CTRL_OFFSET:-}" ] || {
    log_file "rebar: rollback unavailable: missing recorded BDF/ctrl offset"
    return 1
  }
  # Validate the recorded BDF directly, without relying on global discovery
  # (an outside-root-port stray GPU must not prevent restoring this card).
  root_real=$(readlink -f "$SYSFS/bus/pci/devices/$ROOT_PORT" 2>/dev/null || true)
  dev_real=$(readlink -f "$SYSFS/bus/pci/devices/$want_bdf" 2>/dev/null || true)
  if [ -z "$root_real" ] || [ -z "$dev_real" ]; then
    log_file "rebar: rollback unavailable: recorded BDF ${want_bdf} or root port $ROOT_PORT missing"
    return 1
  fi
  case "$dev_real" in
    "$root_real"/*) ;;
    *)
      log_file "rebar: refusing rollback: recorded BDF $want_bdf is not under root port $ROOT_PORT"
      return 1 ;;
  esac
  if ! gpu_bdf_direct_identity "$want_bdf"; then
    log_file "rebar: rollback unavailable: recorded BDF $want_bdf failed direct identity check"
    return 1
  fi
  short=${want_bdf#0000:}
  ctrl_off=$(printf '0x%x.l' "$REBAR_CTRL_OFFSET")
  log_file "rebar: rolling back control and command register on $want_bdf after failed removal"
  if ! sysfs_cmd_timeout 10 setpci -s "$short" "$ctrl_off=$(printf '%08x' "$REBAR_OLD_CTRL")" >/dev/null 2>&1; then
    log_file "rebar: rollback ctrl write failed on $want_bdf"
    rc=1
  fi
  if ! sysfs_cmd_timeout 10 setpci -s "$short" "0x04.w=$(printf '%04x' "$REBAR_OLD_CMD")" >/dev/null 2>&1; then
    log_file "rebar: rollback command write failed on $want_bdf"
    rc=1
  fi
  if [ "$rc" -eq 0 ]; then
    log_file "rebar: rollback applied on $want_bdf"
  else
    log_file "rebar: rollback unavailable/failed on $want_bdf"
  fi
  return "$rc"
}

restore_rebar_16g() {
  validate_rebar_16g || return 1
  local ctrl=$REBAR_CTRL ctrl_off=$REBAR_CTRL_OFFSET
  local size_idx=$(((ctrl >> 8) & 0x1f))
  local ctrl_hex target old_cmd_hex old_cmd new_cmd after_hex after size_changed=0
  ctrl_hex=$(printf '%08x' "$ctrl")
  old_cmd_hex=$(pci_read_reg 0x04 w 4) || { log_file "rebar: cannot read command register"; return 1; }
  old_cmd=$((16#$old_cmd_hex))
  new_cmd=$((old_cmd & ~0x0002))    # clear Memory Space Enable only
  target=$(((ctrl & ~0x1f00) | (REBAR_BAR2_SIZE_INDEX << 8)))
  if [ "$size_idx" -ne "$REBAR_BAR2_SIZE_INDEX" ]; then size_changed=1; fi
  REBAR_BDF=$GPU_BDF
  if [ "$size_changed" -eq 0 ] && [ "$new_cmd" -eq "$old_cmd" ]; then
    REBAR_ACTIVE=0
    log_file "rebar: BAR2 already 16GiB and memory decode already clear (ctrl=$ctrl_hex cmd=$old_cmd_hex)"
    return 0
  fi
  REBAR_OLD_CTRL=$ctrl
  REBAR_OLD_CMD=$old_cmd
  REBAR_ACTIVE=1
  log_file "rebar: cap=$(printf '%08x' "$REBAR_CAP") ctrl before=$ctrl_hex target=$(printf '%08x' "$target") cmd=$(printf '%04x' "$old_cmd")->$(printf '%04x' "$new_cmd")"
  if [ "$new_cmd" -ne "$old_cmd" ]; then
    if ! sysfs_cmd_timeout 20 setpci -s "${REBAR_BDF#0000:}" "0x04.w=$(printf '%04x' "$new_cmd")"; then
      log_file "rebar: failed to update command register"
      REBAR_ACTIVE=0
      return 1
    fi
  fi
  if [ "$size_changed" -eq 1 ]; then
    if ! sysfs_cmd_timeout 20 setpci -s "${REBAR_BDF#0000:}" "$(printf '0x%x.l' "$ctrl_off")=$(printf '%08x' "$target")"; then
      log_file "rebar: failed to write control register"
      if rollback_rebar_16g; then
        log_file "rebar: rollback applied after ctrl write failure"
      else
        log_file "rebar: rollback unavailable/failed after ctrl write failure"
      fi
      return 1
    fi
    after_hex=$(pci_read_reg "$ctrl_off" l 8) || after_hex=""
    after=$((16#${after_hex:-0}))
    if [ -z "$after_hex" ] || [ "$after" -ne "$target" ]; then
      log_file "rebar: readback mismatch after=${after_hex:-unreadable} target=$(printf '%08x' "$target")"
      if rollback_rebar_16g; then
        log_file "rebar: rollback applied after ctrl readback mismatch"
      else
        log_file "rebar: rollback unavailable/failed after ctrl readback mismatch"
      fi
      return 1
    fi
  else
    after=$ctrl
  fi
  if [ "$size_changed" -eq 1 ]; then
    log_file "rebar: BAR2 set to 16GiB (ctrl=$(printf '%08x' "$after"), memory decode cleared)"
  else
    log_file "rebar: BAR2 already 16GiB; memory decode cleared before removal (ctrl=$ctrl_hex)"
  fi
  return 0
}

sysfs_cmd_timeout() { # seconds command...
  local to=$1; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout -k 2 "$to" "$@"
  else
    "$@"
  fi
}

prepare_root_removal() {
  find_gpu
  if [ -n "$GPU_DISCOVERY_ERROR" ]; then
    log_file "remove-prep: refusing due to discovery error: $GPU_DISCOVERY_ERROR"
    return 1
  fi
  if [ "$ROOT_PRESENT" -ne 1 ]; then
    log_file "remove-prep: root port $ROOT_PORT is missing"
    return 1
  fi
  if ! unbind_all_below_root; then
    log_file "remove-prep: failed/refused to unbind drivers below root port"
    return 1
  fi
  return 0
}

remove_root_and_rescan() {
  find_gpu
  if [ -n "$GPU_DISCOVERY_ERROR" ]; then
    log_file "rescan: refusing due to discovery error: $GPU_DISCOVERY_ERROR"
    return 1
  fi
  if [ "$ROOT_PRESENT" -ne 1 ]; then
    log_file "rescan: root port $ROOT_PORT is missing"
    return 1
  fi
  log_file "rescan: removing root port $ROOT_PORT"
  if ! sysfs_write "$ROOT_PATH/remove" 1 30; then
    log_file "rescan: root port remove failed/timed out"
    return 1
  fi
  # Removal succeeded: the old device/BDF is gone, so ReBAR rollback is no
  # longer applicable (and must never target a stale BDF after rescan).
  REBAR_ACTIVE=0
  sleep 2
  log_file "rescan: global PCI rescan"
  if ! sysfs_write "$SYSFS/bus/pci/rescan" 1 60; then
    log_file "rescan: global rescan write failed/timed out"
    return 1
  fi
  sleep "$RESCAN_WAIT_SEC"
  for _ in $(seq 1 20); do
    find_gpu
    if [ -n "$GPU_DISCOVERY_ERROR" ]; then
      log_file "rescan: discovery error after rescan: $GPU_DISCOVERY_ERROR"
      return 1
    fi
    if [ "$ROOT_PRESENT" -eq 1 ] && [ -n "$GPU_BDF" ]; then
      log_file "rescan: found B580 at $GPU_BDF"
      return 0
    fi
    sleep 1
  done
  # One retry only if the root port itself did not come back.
  if [ "$ROOT_PRESENT" -ne 1 ]; then
    log_file "rescan: root port missing; one more global rescan"
    sysfs_write "$SYSFS/bus/pci/rescan" 1 60 || true
    sleep "$RESCAN_WAIT_SEC"
    for _ in $(seq 1 15); do
      find_gpu
      if [ -n "$GPU_DISCOVERY_ERROR" ]; then
        log_file "rescan: discovery error after retry: $GPU_DISCOVERY_ERROR"
        return 1
      fi
      if [ "$ROOT_PRESENT" -eq 1 ] && [ -n "$GPU_BDF" ]; then
        log_file "rescan: found B580 at $GPU_BDF after retry"
        return 0
      fi
      sleep 1
    done
  fi
  log_file "rescan: B580 not found after rescan"
  return 1
}

root_port_pm_reset() {
  find_gpu
  if [ -n "$GPU_DISCOVERY_ERROR" ]; then
    log_file "pm_reset: refusing due to discovery error: $GPU_DISCOVERY_ERROR"
    return 1
  fi
  if [ "$ROOT_PRESENT" -ne 1 ] || [ ! -e "$ROOT_PATH/reset" ]; then
    log_file "pm_reset: $ROOT_PATH/reset missing"
    return 1
  fi
  log_file "pm_reset: resetting root port $ROOT_PORT"
  if ! sysfs_write "$ROOT_PATH/reset" 1 30; then
    log_file "pm_reset: write failed/timed out"
    return 1
  fi
  sleep 3
  find_gpu
  if [ -n "$GPU_DISCOVERY_ERROR" ]; then
    log_file "pm_reset: discovery error after reset: $GPU_DISCOVERY_ERROR"
    return 1
  fi
  return 0
}

wait_verify_healthy() {
  local _
  for _ in $(seq 1 15); do
    check_health
    [ "${#ISSUES[@]}" -eq 0 ] && return 0
    sleep 1
  done
  return 1
}

heal_hardware() {
  command -v setpci >/dev/null 2>&1 || { log_file "heal: setpci not installed"; return 1; }
  if [ "$(id -u)" -ne 0 ]; then
    log_file "heal: must run as root"
    return 1
  fi
  find_gpu
  check_health
  local root_rescanned=0
  if [ -n "$GPU_DISCOVERY_ERROR" ]; then
    log_file "heal: refusing recovery: $GPU_DISCOVERY_ERROR"
    return 1
  fi
  if [ "${#GPU_SIBLINGS[@]}" -gt 0 ]; then
    log_file "heal: refusing unexpected sibling drivers: ${GPU_SIBLINGS[*]}"
    return 1
  fi

  if [ "$ROOT_PRESENT" -ne 1 ]; then
    log_file "heal: root port missing; rescanning PCI bus"
    sysfs_write "$SYSFS/bus/pci/rescan" 1 60 || true
    sleep "$RESCAN_WAIT_SEC"
    find_gpu
    root_rescanned=1
  fi
  if [ "$ROOT_PRESENT" -ne 1 ]; then
    log_file "heal: root port $ROOT_PORT did not reappear; manual host reboot/power cycle required"
    return 1
  fi
  if [ "$root_rescanned" -eq 1 ] && gpu_readable && wait_verify_healthy; then
    log_file "heal: root bus rescan restored healthy state"
    return 0
  fi

  # If the device is missing/unreadable/D3cold, power the slot back first.
  if ! gpu_readable; then
    log_file "heal: GPU missing or config unreadable; trying root-port PM reset"
    if ! unbind_all_below_root; then
      log_file "heal: failed/refused to unbind drivers below root port; refusing PM reset"
      return 1
    fi
    if root_port_pm_reset; then
      sleep 2
      find_gpu
      if gpu_readable && wait_verify_healthy; then
        log_file "heal: root-port PM reset restored healthy state"
        return 0
      fi
    else
      log_file "heal: root-port PM reset failed; trying remove/rescan"
    fi
    find_gpu
    if ! gpu_readable; then
      log_file "heal: still unreadable after PM reset; removing root port and rescanning"
      if ! prepare_root_removal; then
        log_file "heal: drivers could not be validated/unbound before root-port removal"
        return 1
      fi
      if ! remove_root_and_rescan; then
        log_file "heal: root-port remove/rescan failed; manual recovery required"
        return 1
      fi
      find_gpu
    fi
  fi
  if ! gpu_readable; then
    log_file "heal: GPU config still unreadable after re-enumeration; manual recovery required"
    return 1
  fi

  # Reload BAR size now that config is readable.
  local bar2
  bar2=$(bar2_size_bytes || echo 0)
  local drv
  if [ -L "$GPU_PATH/driver" ]; then
    drv=$(basename "$(readlink "$GPU_PATH/driver" 2>/dev/null || echo none)")
  else
    drv="none"
  fi

  # Fast path: already 16 GiB + xe bound -> standard bus reset.
  if [ "$bar2" -ge "$EXPECTED_BAR2_BYTES" ] && [ "$drv" = "xe" ]; then
    log_file "heal: trying standard reset (unbind -> reset_subordinate -> bind) on $GPU_BDF"
    if unbind_all_below_root; then
      if sysfs_write "$ROOT_PATH/reset_subordinate" 1 30; then
        sleep "$SETTLE_SEC"
        if bind_xe; then
          if wait_verify_healthy; then
            log_file "heal: standard reset verified healthy"
            return 0
          fi
        fi
      else
        log_file "heal: reset_subordinate write failed/timed out"
      fi
    fi
    log_file "heal: standard reset did not verify; escalating to live re-enumeration"
    find_gpu
    check_health
  elif [ "$bar2" -ge "$EXPECTED_BAR2_BYTES" ] && [ "$drv" != "xe" ]; then
    log_file "heal: $GPU_BDF unbound with 16GiB BAR; trying xe bind"
    if bind_xe && wait_verify_healthy; then
      log_file "heal: xe bind verified healthy"
      return 0
    fi
    find_gpu
    check_health
  fi

  # If the failed standard reset left it unreadable, recover power/state.
  if ! gpu_readable; then
    log_file "heal: GPU unreadable after failed attempt; root-port PM reset"
    if ! unbind_all_below_root; then
      log_file "heal: failed/refused to unbind after failed reset; not resetting root port"
      return 1
    fi
    if root_port_pm_reset; then
      sleep 2
      find_gpu
    else
      log_file "heal: PM reset after failed attempt failed; trying remove/rescan"
    fi
    if ! gpu_readable; then
      log_file "heal: still unreadable after failed-attempt PM reset; removing root port"
      if ! prepare_root_removal; then
        log_file "heal: drivers could not be validated/unbound before root-port removal"
        return 1
      fi
      if ! remove_root_and_rescan; then
        log_file "heal: root-port remove/rescan failed; manual recovery required"
        return 1
      fi
      find_gpu
    fi
  fi
  if ! gpu_readable; then
    log_file "heal: GPU config unreadable; manual recovery required"
    return 1
  fi

  # Live re-enumeration with ReBAR 16 GiB. Validate ReBAR before unbinding so
  # unsupported/missing capability leaves xe bound.
  if ! validate_rebar_16g; then
    log_file "heal: ReBAR 16GiB capability validation failed before unbind"
    return 1
  fi
  if ! unbind_all_below_root; then
    log_file "heal: could not clear drivers below root port; refusing root-port removal"
    return 1
  fi
  find_gpu
  if ! restore_rebar_16g; then
    log_file "heal: ReBAR 16GiB restoration failed"
    return 1
  fi
  if ! remove_root_and_rescan; then
    if [ "$REBAR_ACTIVE" -eq 1 ]; then
      if rollback_rebar_16g; then
        log_file "heal: root-port remove/rescan failed; ReBAR rollback applied"
      else
        log_file "heal: root-port remove/rescan failed; ReBAR rollback unavailable/failed"
      fi
    else
      log_file "heal: root-port remove/rescan failed; no ReBAR rollback active"
    fi
    return 1
  fi
  find_gpu
  if ! gpu_readable; then
    log_file "heal: GPU not readable after remove/rescan; trying root-port PM reset"
    if ! unbind_all_below_root; then
      log_file "heal: failed/refused to unbind after first re-enumeration"
      return 1
    fi
    if root_port_pm_reset; then
      sleep 2
      find_gpu
    fi
    if gpu_readable; then
      if ! validate_rebar_16g; then return 1; fi
      if ! unbind_all_below_root; then return 1; fi
      if ! restore_rebar_16g; then return 1; fi
      if ! remove_root_and_rescan; then
        if [ "$REBAR_ACTIVE" -eq 1 ]; then
          if rollback_rebar_16g; then
            log_file "heal: second root-port remove/rescan failed; ReBAR rollback applied"
          else
            log_file "heal: second root-port remove/rescan failed; ReBAR rollback unavailable/failed"
          fi
        else
          log_file "heal: second root-port remove/rescan failed; no ReBAR rollback active"
        fi
        return 1
      fi
      find_gpu
    fi
  fi
  if ! gpu_readable; then
    log_file "heal: GPU unreadable after re-enumeration; manual recovery required"
    return 1
  fi

  if ! bind_xe; then
    log_file "heal: xe bind failed after re-enumeration"
    return 1
  fi
  if wait_verify_healthy; then
    log_file "heal: live re-enumeration verified healthy on $GPU_BDF"
    return 0
  fi
  log_file "heal: verification failed after re-enumeration: $ISSUE_STR"
  return 1
}

# ---------- workload coordination (host-side, optional) ----------

_DOCKER_OK=-1
_DOCKER_HELPER_OK=-1

# A managed workload exists if there is a container name or any custom hook.
workload_managed() {
  [ -n "$STRATA_CONTAINER" ] || [ -n "$WORKLOAD_STATUS_CMD" ] ||
    [ -n "$WORKLOAD_STOP_CMD" ] || [ -n "$WORKLOAD_START_CMD" ]
}

# Automatic starts after heal/pending restart are enabled only when the config
# flag is 1 and this invocation did not pass --no-restart.
workload_auto_start_enabled() {
  [ "$WORKLOAD_START_AFTER_HEAL" = "1" ] && [ "$NO_RESTART" -ne 1 ]
}

# Probe docker exec; stdout discarded, stderr captured to distinguish a real
# command exit (1 with no stderr) from a Docker daemon/exec error (unknown).
# Return 0, 1 (clean nonzero), or 2 (timeout/error/docker failure).
docker_exec_probe() { # timeout_sec docker-args...
  local to=$1; shift
  local err rc
  err=$(timeout "$to" docker exec "$STRATA_CONTAINER" "$@" 2>&1 >/dev/null)
  rc=$?
  if [ "$rc" -eq 0 ]; then
    return 0
  fi
  if [ "$rc" -eq 1 ] && [ -z "$err" ]; then
    return 1
  fi
  log_file "workload: docker exec probe failed (rc=$rc): $(printf '%s' "$err" | tr '\n\r' '  ')"
  return 2
}

# Return 0 = container exists and is running, 1 = confirmed absent,
# 2 = unknown (daemon/inspect failed or timed out), 3 = exists but stopped.
docker_container_ok() {
  if [ "$_DOCKER_OK" -ne -1 ]; then return "$_DOCKER_OK"; fi
  if [ -z "$STRATA_CONTAINER" ]; then
    _DOCKER_OK=1; return 1
  fi
  if ! command -v docker >/dev/null 2>&1; then
    log_file "workload: docker command unavailable; cannot inspect $STRATA_CONTAINER"
    _DOCKER_OK=2; return 2
  fi
  local out rc
  out=$(timeout 10 docker inspect -f '{{.State.Running}}' "$STRATA_CONTAINER" 2>&1)
  rc=$?
  out=$(printf '%s' "$out" | tr -d '\r\n')
  if [ "$rc" -eq 0 ]; then
    case "$out" in
      true)
        _DOCKER_OK=0; return 0 ;;
      false)
        _DOCKER_OK=3; return 3 ;;
      *)
        log_file "workload: unexpected docker inspect state '${out:-empty}'"
        _DOCKER_OK=2; return 2 ;;
    esac
  fi
  if [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -qiE 'no such (object|container):'; then
    _DOCKER_OK=1; return 1
  fi
  # Timeout or any other inspect failure is NOT proof the container is gone.
  log_file "workload: docker inspect $STRATA_CONTAINER failed (rc=$rc); refusing to assume workload is stopped"
  _DOCKER_OK=2; return 2
}

# Return 0 = helper present, 1 = confirmed absent, 2 = exec failed/unknown,
# 3 = container exists but is stopped.
docker_helper_ok() {
  if [ "$_DOCKER_HELPER_OK" -ne -1 ]; then return "$_DOCKER_HELPER_OK"; fi
  local rc
  docker_container_ok
  rc=$?
  if [ "$rc" -ne 0 ]; then
    _DOCKER_HELPER_OK=$rc
    return "$rc"
  fi
  docker_exec_probe 10 test -x "$STRATA_HELPER"
  rc=$?
  _DOCKER_HELPER_OK=$rc
  return "$rc"
}

# Return 0 = running, 1 = confirmed stopped/absent, 2 = unknown/failed to
# check, 3 = no managed workload configured (STRATA_CONTAINER empty + no hooks).
workload_running() {
  if ! workload_managed; then
    return 3
  fi
  if [ -n "$WORKLOAD_STATUS_CMD" ]; then
    timeout 15 bash -c "$WORKLOAD_STATUS_CMD" >/dev/null 2>&1
    local hrc=$?
    [ "$hrc" -eq 0 ] && return 0
    [ "$hrc" -eq 1 ] && return 1
    log_file "workload: status hook exited $hrc (expected 0=running or 1=stopped)"
    return 2
  fi
  local rc
  docker_container_ok
  rc=$?
  if [ "$rc" -eq 1 ] || [ "$rc" -eq 3 ]; then
    return 1
  fi
  [ "$rc" -eq 0 ] || return 2
  docker_helper_ok
  rc=$?
  if [ "$rc" -eq 2 ]; then
    return 2
  fi
  if [ "$rc" -eq 0 ]; then
    docker_exec_probe 15 "$STRATA_HELPER" status
    rc=$?
    if [ "$rc" -le 1 ]; then return "$rc"; fi
    return 2
  fi
  docker_exec_probe 10 test -f /root/Projects/strata-qwen4/serve-service.sh
  rc=$?
  if [ "$rc" -eq 0 ]; then
    docker_exec_probe 10 sh -c 'p=/root/Projects/strata-qwen4/strata-service-8090.pid; [ -s "$p" ] || exit 1; pid=$(cat "$p"); case "$pid" in ""|*[!0-9]*) exit 1;; esac; kill -0 "$pid" 2>/dev/null || exit 1; cmd=$(tr "\\0" " " < "/proc/$pid/cmdline" 2>/dev/null) || exit 1; case "$cmd" in *strata*" serve "*) exit 0;; esac; exit 1'
    rc=$?
    if [ "$rc" -le 1 ]; then return "$rc"; fi
    return 2
  fi
  if [ "$rc" -eq 1 ]; then return 1; fi
  return 2
}

workload_stop() {
  if ! workload_managed; then
    return 0
  fi
  if [ -n "$WORKLOAD_STOP_CMD" ]; then
    log_file "workload: running configured stop command"
    timeout 120 bash -c "$WORKLOAD_STOP_CMD"
    return $?
  fi
  local rc
  docker_container_ok
  rc=$?
  if [ "$rc" -eq 1 ] || [ "$rc" -eq 3 ]; then
    return 0
  fi
  [ "$rc" -eq 0 ] || return 1
  docker_helper_ok
  rc=$?
  if [ "$rc" -eq 0 ]; then
    log_file "workload: stopping Strata via $STRATA_HELPER in $STRATA_CONTAINER"
    timeout 45 docker exec "$STRATA_CONTAINER" "$STRATA_HELPER" stop
    return $?
  fi
  [ "$rc" -eq 2 ] && return 1
  docker_exec_probe 10 test -f /root/Projects/strata-qwen4/serve-service.sh
  if [ "$?" -eq 0 ]; then
    log_file "workload: stopping Strata via fallback serve-service.sh in $STRATA_CONTAINER"
    timeout 45 docker exec "$STRATA_CONTAINER" /root/Projects/strata-qwen4/serve-service.sh stop
    return $?
  fi
  return 1
}

workload_start() {
  if ! workload_managed; then
    log_file "workload: no managed workload configured (STRATA_CONTAINER empty, no hooks); nothing to start"
    return 0
  fi
  if [ -n "$WORKLOAD_START_CMD" ]; then
    log_file "workload: running configured start command"
    timeout 240 bash -c "$WORKLOAD_START_CMD"
    return $?
  fi
  local rc
  docker_container_ok
  rc=$?
  if [ "$rc" -eq 1 ]; then
    log_file "workload: managed container $STRATA_CONTAINER not found; cannot start"
    return 1
  fi
  [ "$rc" -eq 2 ] && return 1
  if [ "$rc" -eq 3 ]; then
    log_file "workload: starting stopped container $STRATA_CONTAINER"
    if ! timeout 60 docker start "$STRATA_CONTAINER" >/dev/null 2>&1; then
      log_file "workload: docker start $STRATA_CONTAINER failed"
      return 1
    fi
    _DOCKER_OK=0
  fi
  docker_helper_ok
  rc=$?
  if [ "$rc" -eq 0 ]; then
    log_file "workload: starting Strata via $STRATA_HELPER in $STRATA_CONTAINER"
    timeout 240 docker exec "$STRATA_CONTAINER" "$STRATA_HELPER" start
    return $?
  fi
  [ "$rc" -eq 2 ] && return 1
  docker_exec_probe 10 test -f /root/Projects/strata-qwen4/serve-service.sh
  if [ "$?" -eq 0 ]; then
    log_file "workload: starting Strata via fallback serve-service.sh in $STRATA_CONTAINER"
    timeout 240 docker exec "$STRATA_CONTAINER" /root/Projects/strata-qwen4/serve-service.sh start
    return $?
  fi
  log_file "workload: no start helper available"
  return 1
}

# ---------- commands ----------

cmd_status() {
  load_state
  check_boot_change
  check_health
  print_status
  [ "${#ISSUES[@]}" -eq 0 ] && [ "$DMESG_OK" -eq 1 ]
}

cmd_unblock() {
  if ! command -v flock >/dev/null 2>&1; then
    fail_msg "required host command missing: flock"
    return 2
  fi
  mkdir -p "$STATE_DIR" || { fail_msg "cannot create $STATE_DIR"; return 2; }
  chmod 700 "$STATE_DIR" 2>/dev/null || true
  exec 9>"$LOCK_FILE" || { fail_msg "cannot open lock $LOCK_FILE"; return 2; }
  if ! flock -n 9; then
    fail_msg "another check/heal/unblock is running; cannot unblock now"
    return 1
  fi
  load_state
  check_boot_change
  S_BOOT_ID=$(boot_id)
  S_BLOCKED=0
  S_BLOCKED_REASON=""
  S_FAIL_COUNT=0
  S_LAST_ATTEMPT_EPOCH=0
  S_LAST_ALERT_EPOCH=0
  S_LAST_ACTION="unblocked"
  if persist_state; then
    say "b580-autoheal: blocked/failure/cooldown state cleared"
    return 0
  fi
  return 2
}

cmd_autoheal() {
  if [ "$(id -u)" -ne 0 ]; then
    fail_msg "autoheal must run as root on the Unraid host"
    return 2
  fi
  if ! command -v flock >/dev/null 2>&1; then
    fail_msg "required host command missing: flock"
    return 2
  fi
  if ! command -v setpci >/dev/null 2>&1; then
    fail_msg "required host command missing: setpci"
    return 2
  fi
  mkdir -p "$STATE_DIR" || { fail_msg "cannot create $STATE_DIR"; return 2; }
  chmod 700 "$STATE_DIR" 2>/dev/null || true
  exec 9>"$LOCK_FILE" || { fail_msg "cannot open lock $LOCK_FILE"; return 2; }
  if ! flock -n 9; then
    fail_msg "another check/heal/unblock is running (lock $LOCK_FILE busy); if this persists, a previous sysfs write may be wedged in the kernel"
    return 75
  fi

  load_state
  check_boot_change
  local now
  now=$(date +%s)
  S_LAST_CHECK_EPOCH=$now
  if ! persist_state; then
    return 2
  fi
  check_health

  if [ "${#ISSUES[@]}" -eq 0 ]; then
    if [ "$DMESG_OK" -ne 1 ]; then
      fail_msg "dmesg unavailable; cannot rule out an xe kernel wedge; not reporting healthy or clearing state"
      return 1
    fi
    if [ "${S_WORKLOAD_RESTART_PENDING:-0}" -eq 1 ]; then
      if workload_auto_start_enabled; then
        act "workload restart pending; restarting before reporting healthy"
        if workload_start; then
          S_WORKLOAD_RESTART_PENDING=0
          act "workload restarted"
        else
          S_LAST_ACTION="healthy_workload_start_failed"
          if [ $((now - S_LAST_ALERT_EPOCH)) -ge 86400 ]; then
            S_LAST_ALERT_EPOCH=$now
            persist_state || true
            fail_msg "GPU healthy but pending workload restart failed; start it manually"
          else
            log_file "GPU healthy but pending workload restart still failing; alert suppressed"
            persist_state || true
          fi
          return 1
        fi
      else
        log_file "GPU healthy; pending workload restart suppressed by WORKLOAD_START_AFTER_HEAL=${WORKLOAD_START_AFTER_HEAL}/--no-restart (still pending)"
      fi
    fi
    # Healthy: clear any stale block/failure state.
    if [ "$S_BLOCKED" -eq 1 ] || [ "$S_FAIL_COUNT" -gt 0 ]; then
      log_file "healthy again; clearing blocked=$S_BLOCKED failures=$S_FAIL_COUNT"
    fi
    S_FAIL_COUNT=0
    S_BLOCKED=0
    S_BLOCKED_REASON=""
    S_LAST_SUCCESS_EPOCH=$now
    S_LAST_BDF=${GPU_BDF:-$S_LAST_BDF}
    S_LAST_ACTION="healthy"
    if ! persist_state; then return 2; fi
    say "B580 healthy (bdf=${GPU_BDF:-none})"
    return 0
  fi

  if [ "$S_BLOCKED" -eq 1 ] && [ "$FORCE" -ne 1 ]; then
    if [ $((now - S_LAST_ALERT_EPOCH)) -ge 86400 ]; then
      S_LAST_ALERT_EPOCH=$now
      persist_state || true
      fail_msg "heal is blocked (${S_BLOCKED_REASON:-manual intervention}); run unblock after repairing or use --force to retry once [issues: $ISSUE_STR]"
    fi
    return 1
  fi

  if [ "$S_LAST_ATTEMPT_EPOCH" -gt 0 ] && [ $((now - S_LAST_ATTEMPT_EPOCH)) -lt "$COOLDOWN_SEC" ] && [ "$FORCE" -ne 1 ]; then
    local left=$((COOLDOWN_SEC - (now - S_LAST_ATTEMPT_EPOCH)))
    log_file "cooldown: ${left}s remaining; skipping heal [issues: $ISSUE_STR]"
    [ "$QUIET" = 1 ] || say "b580-autoheal: cooldown ${left}s; not retrying yet"
    return 1
  fi

  if [ "$DMESG_OK" -ne 1 ]; then
    log_file "warning: dmesg unavailable; healing only on structural issues [$ISSUE_STR]"
  fi
  log_file "issue detected: $ISSUE_STR (bdf=${GPU_BDF:-none} root_port=$ROOT_PORT)"
  [ "$QUIET" = 1 ] || say "B580 issue: $ISSUE_STR"
  S_LAST_ATTEMPT_EPOCH=$now
  S_LAST_ACTION="healing"
  S_LAST_BDF=${GPU_BDF:-}
  if ! persist_state; then
    return 2
  fi

  # Stop workloads before any hardware mutation if one is running.
  local stopped=0 start_stopped=0 wr
  local restart_pending=${S_WORKLOAD_RESTART_PENDING:-0}
  workload_running
  wr=$?
  if [ "$wr" -eq 2 ]; then
    S_LAST_ACTION="workload_status_unknown"
    persist_state || true
    fail_msg "cannot determine whether the GPU workload is running; refusing to reset"
    return 1
  fi
  if [ "$wr" -eq 3 ]; then
    if [ "${S_WORKLOAD_RESTART_PENDING:-0}" -eq 1 ]; then
      log_file "workload: no managed workload configured; clearing stale pending restart"
      S_WORKLOAD_RESTART_PENDING=0
      restart_pending=0
    fi
  fi
  if [ "$wr" -eq 0 ]; then
    act "workload running; stopping before GPU recovery"
    if ! workload_stop; then
      S_FAIL_COUNT=$((S_FAIL_COUNT + 1))
      S_LAST_ACTION="workload_stop_failed"
      if [ "$S_FAIL_COUNT" -ge "$MAX_FAILURES" ]; then
        S_BLOCKED=1
        S_BLOCKED_REASON="workload stop failed repeatedly"
      fi
      S_LAST_ALERT_EPOCH=$now
      persist_state || true
      fail_msg "could not stop GPU workload; refusing to reset [failures=$S_FAIL_COUNT]"
      return 1
    fi
    stopped=1
    act "workload stopped"
  elif [ "$wr" -eq 1 ] && workload_auto_start_enabled; then
    start_stopped=1
    log_file "workload: managed workload confirmed stopped; will start it after a successful heal"
  fi

  local ok=0
  if heal_hardware; then
    ok=1
  fi

  S_LAST_BDF=${GPU_BDF:-$S_LAST_BDF}
  if [ "$ok" -eq 1 ] && [ "$DMESG_OK" -ne 1 ]; then
    # Structural recovery succeeded, but without dmesg we cannot rule out a
    # current kernel wedge: do not report success or clear blocked state.
    S_FAIL_COUNT=$((S_FAIL_COUNT + 1))
    S_LAST_ACTION="healed_dmesg_unavailable"
    S_LAST_ALERT_EPOCH=$now
    if [ "$S_FAIL_COUNT" -ge "$MAX_FAILURES" ]; then
      S_BLOCKED=1
      S_BLOCKED_REASON="healed but dmesg unavailable for verification"
    fi
    if { [ "$stopped" -eq 1 ] || [ "$restart_pending" -eq 1 ] ||
         [ "$start_stopped" -eq 1 ]; } && [ "$NO_RESTART" -ne 1 ]; then
      S_WORKLOAD_RESTART_PENDING=1
    fi
    persist_state || true
    fail_msg "hardware recovery could not be verified (dmesg unavailable); not reporting success or clearing state"
    return 1
  fi
  if [ "$ok" -eq 1 ]; then
    local want_restart=0
    S_FAIL_COUNT=0
    S_BLOCKED=0
    S_BLOCKED_REASON=""
    S_LAST_SUCCESS_EPOCH=$(date +%s)
    S_LAST_ACTION="healed"
    if [ "$stopped" -eq 1 ] || [ "$restart_pending" -eq 1 ] ||
       [ "$start_stopped" -eq 1 ]; then
      want_restart=1
      if [ "$NO_RESTART" -ne 1 ]; then
        S_WORKLOAD_RESTART_PENDING=1
      fi
    fi
    persist_state || true
    act "hardware recovery verified healthy: bdf=${GPU_BDF:-unknown} bar2=$(fmt_bytes "$BAR2_BYTES") driver=$GPU_DRIVER power=$GPU_POWER"

    if [ "$want_restart" -eq 1 ] && workload_auto_start_enabled; then
      act "restarting GPU workload"
      if workload_start; then
        S_WORKLOAD_RESTART_PENDING=0
        S_LAST_ACTION="healed"
        if ! persist_state; then
          fail_msg "hardware recovered and workload restarted, but state could not be saved"
          return 1
        fi
        act "workload start command succeeded; verify service health"
        say "B580 recovered and workload restarted"
        return 0
      fi
      S_WORKLOAD_RESTART_PENDING=1
      S_LAST_ACTION="healed_workload_start_failed"
      persist_state || true
      fail_msg "GPU is healthy but workload restart failed; will retry on next healthy run"
      return 1
    fi
    if [ "$want_restart" -eq 1 ]; then
      log_file "heal succeeded; workload start suppressed (WORKLOAD_START_AFTER_HEAL=${WORKLOAD_START_AFTER_HEAL}, no_restart=${NO_RESTART}); pending_restart=${S_WORKLOAD_RESTART_PENDING:-0}"
    fi
    say "B580 recovered"
    return 0
  fi

  S_FAIL_COUNT=$((S_FAIL_COUNT + 1))
  S_LAST_ACTION="heal_failed"
  S_LAST_ALERT_EPOCH=$now
  if [ "$S_FAIL_COUNT" -ge "$MAX_FAILURES" ]; then
    S_BLOCKED=1
    S_BLOCKED_REASON="heal failed $S_FAIL_COUNT consecutive times"
  fi
  if { [ "$stopped" -eq 1 ] || [ "$restart_pending" -eq 1 ] ||
       [ "$start_stopped" -eq 1 ]; } && [ "$NO_RESTART" -ne 1 ]; then
    S_WORKLOAD_RESTART_PENDING=1
    log_file "heal failed; workload left stopped and restart is pending"
  fi
  persist_state || true
  fail_msg "recovery failed (failures=$S_FAIL_COUNT/${MAX_FAILURES}, blocked=$S_BLOCKED): $ISSUE_STR; see $LOG_FILE"
  return 1
}

while [ $# -gt 0 ]; do
  case "$1" in
    status|check) MODE="status" ;;
    autoheal|heal) MODE="autoheal" ;;
    unblock) MODE="unblock" ;;
    --quiet) QUIET=1 ;;
    --force) FORCE=1 ;;
    --no-restart) NO_RESTART=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "b580-autoheal: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

case "$MODE" in
  status) cmd_status; exit $? ;;
  autoheal) cmd_autoheal; exit $? ;;
  unblock) cmd_unblock; exit $? ;;
esac
