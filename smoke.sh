#!/bin/sh
# smoke.sh - hit endpoints and fail on closed connections, auth gates, or 5xx.
#
# Default is SAFE/READ-ONLY: GET checks plus GPU POSTs with a body, which v1.2+
# rejects before any hardware access. Optical tray/reset/SCSI mutations require
# an explicit opt-in:
#     SMOKE_OPTICAL_MUTATE=1 ./smoke.sh
# Never run the GPU POSTs without a body here - that resets real hardware.
set -u
BASE=${BASE:-http://127.0.0.1:9000}
DEV=${DEV:-sr0}
SMOKE_OPTICAL_MUTATE=${SMOKE_OPTICAL_MUTATE:-0}
fail=0

check() { # method path [body]
    m=$1; p=$2; b=${3:-}
    if [ "$m" = GET ]; then
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 \
               "$BASE$p")
    else
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 \
               -XPOST "$BASE$p" -d "${b:-{\}}")
    fi
    case "$code" in
        000|"")
            printf 'FAIL %-6s %-34s closed connection\n' "$m" "$p"
            fail=1
            ;;
        401|403|503|5??)
            printf 'FAIL %-6s %-34s unexpected status %s\n' "$m" "$p" "$code"
            fail=1
            ;;
        *)
            printf 'ok   %-6s %-34s %s\n' "$m" "$p" "$code"
            ;;
    esac
}

for p in /health /capabilities /audit /drives /gpu/status; do check GET "$p"; done
for p in "" /disc /identity /health /profiles /speed; do
    check GET "/drive/$DEV$p"
done

if [ "$SMOKE_OPTICAL_MUTATE" = "1" ]; then
    for p in open close cycle speed diag usb/reset recover scsi speed/probe; do
        check POST "/drive/$DEV/$p"
    done
else
    printf 'skip   optical POST actions (opt-in: SMOKE_OPTICAL_MUTATE=1)\n'
fi

# Only test GPU body rejection against a sidecar known to have it (>=1.2.0);
# an older deployed build must not receive POST /gpu/reset at all.
GPU_BODY_CHECKS=0
caps=$(curl -s --max-time 10 "$BASE/capabilities" || true)
if printf '%s' "$caps" | python3 -c 'import json,sys
try:
    v = json.load(sys.stdin).get("version", "")
    parts = [int(x) for x in v.split(".")[:3]]
    raise SystemExit(0 if parts >= [1, 2, 0] else 1)
except Exception:
    raise SystemExit(1)' 2>/dev/null; then
    GPU_BODY_CHECKS=1
fi

if [ "$GPU_BODY_CHECKS" = "1" ]; then
    # POSTing a body proves reachability without a token and is rejected (400)
    # before any hardware action.
    for p in /gpu/reset /gpu/recover /gpu/unblock; do
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 \
               -XPOST "$BASE$p" -d '{}')
        if [ "$code" = "400" ]; then
            printf 'ok   %-6s %-34s %s (body rejected before action; no auth)\n' \
                POST "$p" "$code"
        elif [ "$code" = "000" ] || [ -z "$code" ]; then
            printf 'FAIL %-6s %-34s closed connection\n' POST "$p"
            fail=1
        else
            printf 'FAIL %-6s %-34s expected 400, got %s\n' POST "$p" "$code"
            fail=1
        fi
    done
else
    printf 'skip   GPU POST body checks: deployed capabilities version is not >= 1.2.0 or unreadable\n'
fi

[ "$fail" = 0 ] && echo "smoke: all attempted checks passed" || echo "smoke: FAILURES"
exit "$fail"
