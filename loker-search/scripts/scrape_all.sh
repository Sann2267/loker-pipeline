#!/usr/bin/env bash
#
# Batch runner for every province, invoked by `make scrape-all`.
#
# Lives here rather than inline in the Makefile because the deferred-queue logic
# below is real control flow that needs to be readable and testable — see
# tests/test_scrape_all.sh, which drives this script against a fake scraper that
# returns known exit codes.
#
# ---- The problem this solves -------------------------------------------------
# Measured 2026-08-17 over a real 3h52m run: when Instagram throttles this IP it
# accepts the TCP connection and then sends nothing at all. All 172 timeouts that
# day landed between 30000ms and 30029ms — every one burned the full timeout
# ceiling, not a single one arrived late. Retrying immediately against the same
# IP therefore never once succeeded. What did work was elapsed time: the exact
# endpoints that failed all day returned HTTP 200 in 0.3-0.9s about two hours
# later.
#
# So a throttled province (exit 4 = RUN INCOMPLETE, set by src/main.py when the
# circuit breaker trips) is NOT retried on the spot. It goes onto a deferred
# queue and is re-attempted only after every other province has had its turn,
# which buys the one thing that actually helps. Its uncrawled accounts were
# deliberately left off the checkpoint (src/storage/checkpoint.py), so a later
# pass resumes where it stopped instead of redoing finished work.
#
# Exit codes from `python -m src` (see src/main.py):
#   0   complete
#   1   crashed (genuine one-off) -> retried in place, up to RETRIES
#   2   bad config                -> abort the whole batch
#   3   Instagram payload shape changed -> abort (every province would hit it)
#   4   RUN INCOMPLETE, throttled  -> defer to the end
#   130 Ctrl-C                     -> abort
set -uo pipefail

PYTHON="${PYTHON:-.venv/bin/python}"
LOG_DIR="${LOG_DIR:-logs/make-runs}"
RETRIES="${RETRIES:-1}"
RETRY_DELAY="${RETRY_DELAY:-30}"
PROVINCE_DELAY="${PROVINCE_DELAY:-20}"
DEFERRED_PASSES="${DEFERRED_PASSES:-2}"
DEFERRED_DELAY="${DEFERRED_DELAY:-600}"
LOCATIONS="${LOCATIONS:-config/locations.json}"
# Extra args for the scraper (e.g. --start-date ...). Word-split on purpose.
DATE_ARGS="${DATE_ARGS:-}"

mkdir -p "$LOG_DIR"
FAILED_FILE="$LOG_DIR/failed-provinces.txt"
: > "$FAILED_FILE"

deferred=()
failed=()
completed=0

run_province() {
    # Echoes nothing; returns the scraper's exit code.
    # shellcheck disable=SC2086
    "$PYTHON" -m src --province "$1" $DATE_ARGS
}

abort_if_fatal() {
    local code="$1" province="$2"
    case "$code" in
        2|3|130)
            echo
            echo "!!! $province exited $code — not retryable, stopping the whole batch."
            echo "    2=config error, 3=Instagram response shape changed, 130=interrupted"
            if [ ${#deferred[@]} -gt 0 ]; then
                printf '%s\n' "${deferred[@]}" >> "$FAILED_FILE"
            fi
            exit "$code"
            ;;
    esac
}

# ---- pass 1: every province, in order ---------------------------------------
# `tr -d '\r'` is not cosmetic. A Windows-native Python writes CRLF on stdout
# and `mapfile -t` strips only the LF, so every province name kept a trailing
# CR: `--province "Aceh<CR>"` matches nothing in locations.json, the scraper
# exits 2 (bad config), and abort_if_fatal kills the whole batch on the first
# province before a single request is made. On Linux there is no CR to strip,
# so this is a no-op there.
mapfile -t provinces < <("$PYTHON" -c "
import json
print(chr(10).join(p['name'] for p in json.load(open('$LOCATIONS'))['provinces']))
" | tr -d '\r')
total=${#provinces[@]}
if [ "$total" -eq 0 ]; then
    echo "No provinces found in $LOCATIONS" >&2
    exit 2
fi

echo "########################################################################"
echo "# PASS 1 — $total province(s)"
echo "########################################################################"

for i in "${!provinces[@]}"; do
    province="${provinces[$i]}"
    echo
    echo "=== [$((i + 1))/$total] $province ==="

    attempt=0
    while :; do
        # Capture with `cmd && code=0 || code=$?`, NOT `if cmd; then...fi; code=$?`
        # — when an if's condition is false and no else runs, POSIX defines the
        # if statement's own status as 0, so $? afterwards is always 0 no matter
        # what the command returned. That silently defeated this exact check
        # during testing until it was verified against known exit codes.
        run_province "$province" && code=0 || code=$?

        if [ "$code" -eq 0 ]; then
            completed=$((completed + 1))
            break
        fi
        abort_if_fatal "$code" "$province"

        if [ "$code" -eq 4 ]; then
            echo "--- $province throttled (exit 4) — deferring to the end of the batch."
            echo "    Retrying now would hit the same IP-level throttle; time is what clears it."
            deferred+=("$province")
            break
        fi

        # Anything else (exit 1) is a genuine crash, worth one quick retry.
        if [ "$attempt" -ge "$RETRIES" ]; then
            echo "!!! $province still failing after $RETRIES in-place retry/retries (exit $code)."
            failed+=("$province")
            break
        fi
        attempt=$((attempt + 1))
        echo "  crash (exit $code) — in-place retry $attempt/$RETRIES in ${RETRY_DELAY}s"
        sleep "$RETRY_DELAY"
    done

    if [ $((i + 1)) -lt "$total" ]; then
        sleep "$PROVINCE_DELAY"
    fi
done

# ---- deferred passes: the throttled ones, after time has passed --------------
pass=0
while [ ${#deferred[@]} -gt 0 ] && [ "$pass" -lt "$DEFERRED_PASSES" ]; do
    pass=$((pass + 1))
    echo
    echo "########################################################################"
    echo "# DEFERRED PASS $pass/$DEFERRED_PASSES — ${#deferred[@]} throttled province(s)"
    echo "# waiting ${DEFERRED_DELAY}s first, to let the IP-level throttle clear"
    echo "########################################################################"
    sleep "$DEFERRED_DELAY"

    still_deferred=()
    for j in "${!deferred[@]}"; do
        province="${deferred[$j]}"
        echo
        echo "=== [deferred $((j + 1))/${#deferred[@]}] $province ==="
        run_province "$province" && code=0 || code=$?

        if [ "$code" -eq 0 ]; then
            completed=$((completed + 1))
            continue
        fi
        abort_if_fatal "$code" "$province"

        if [ "$code" -eq 4 ]; then
            echo "--- $province still throttled."
            still_deferred+=("$province")
        else
            echo "!!! $province failed with exit $code."
            failed+=("$province")
        fi
        sleep "$PROVINCE_DELAY"
    done
    deferred=("${still_deferred[@]:-}")
    # An all-empty assignment above leaves one empty string; drop it.
    if [ ${#deferred[@]} -eq 1 ] && [ -z "${deferred[0]}" ]; then
        deferred=()
    fi
done

# ---- report ------------------------------------------------------------------
echo
echo "########################################################################"
echo "# SUMMARY"
echo "########################################################################"
echo "  completed          : $completed/$total"
echo "  still throttled    : ${#deferred[@]}"
echo "  failed (crash)     : ${#failed[@]}"

if [ ${#deferred[@]} -gt 0 ]; then
    printf '%s\n' "${deferred[@]}" >> "$FAILED_FILE"
    echo
    echo "Still throttled after $DEFERRED_PASSES deferred pass(es):"
    printf '  %s\n' "${deferred[@]}"
fi
if [ ${#failed[@]} -gt 0 ]; then
    printf '%s\n' "${failed[@]}" >> "$FAILED_FILE"
    echo
    echo "Failed with a crash:"
    printf '  %s\n' "${failed[@]}"
fi

if [ -s "$FAILED_FILE" ]; then
    echo
    echo "Listed in $FAILED_FILE. Re-running 'make scrape-all' later is cheap:"
    echo "finished accounts are checkpointed and skipped in seconds, so a second"
    echo "run only re-attempts what these provinces still owe."
    exit 1
fi

rm -f "$FAILED_FILE"
echo
echo "All $total province(s) completed."
