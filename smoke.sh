#!/bin/sh
# smoke.sh - hit every endpoint and fail if any of them closes the connection
# or rejects the request with an auth gate.
#
# A closed connection (curl exit 52/56, or code 000) means an unhandled
# exception in a handler. That is the failure this script exists to catch,
# because a missing helper function only shows up on first use. This service
# has no authentication, so 401/403/503 are also failures.
set -u
BASE=${BASE:-http://127.0.0.1:9000}
DEV=${DEV:-sr0}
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
        401|403|503)
            printf 'FAIL %-6s %-34s unexpected auth/refusal %s\n' "$m" "$p" "$code"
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
for p in open close cycle speed diag usb/reset recover scsi speed/probe; do
    check POST "/drive/$DEV/$p"
done

# POST /gpu/reset with a body is rejected (400) before any hardware access.
# That safely proves the endpoint is reachable without a token or header: it
# must not return 401/503 auth_required. Never call /gpu/reset without a body
# here - that resets real hardware; test that explicitly only when intended.
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 \
       -XPOST "$BASE/gpu/reset" -d '{}')
if [ "$code" = "400" ]; then
    printf 'ok   %-6s %-34s %s (body rejected before reset; no auth)\n' \
        POST /gpu/reset "$code"
elif [ "$code" = "000" ] || [ -z "$code" ]; then
    printf 'FAIL %-6s %-34s closed connection\n' POST /gpu/reset
    fail=1
else
    printf 'FAIL %-6s %-34s expected 400, got %s\n' POST /gpu/reset "$code"
    fail=1
fi

[ "$fail" = 0 ] && echo "smoke: all endpoints answered" || echo "smoke: FAILURES"
exit "$fail"
