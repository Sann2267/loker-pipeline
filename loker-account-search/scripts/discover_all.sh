#!/usr/bin/env bash
#
# Batch runner for every province, invoked by `make discover-all`.
#
# Only 7 of 38 provinces had ever been discovered when this was written, so
# the whole point of this script is to make the other 31 reachable in one
# command without babysitting.
#
# ---- Why throttled provinces are DEFERRED, not retried in place -------------
# Instagram's volume throttle is not a block and not a network fault: the
# request is accepted and then nothing comes back. Retrying immediately on the
# same IP has never once worked. What clears it is elapsed time (~10 idle
# minutes for this tool's request rate). So a province that exits 4 goes to the
# back of the queue and is re-attempted only after every other province has had
# a turn, which buys exactly that.
#
# Resuming is free: research.py skips usernames already in the DB
# (already_seen_usernames unions accounts + rejections), so a deferred pass
# picks up where the first stopped instead of re-fetching.
#
# Exit codes from research.py:
#   0   complete
#   1   crashed          -> retried in place, up to RETRIES
#   2   bad config       -> abort the whole batch
#   4   throttled        -> defer to the end
#   130 Ctrl-C           -> abort
set -uo pipefail

PYTHON="${PYTHON:-venv/bin/python3}"
LOG_DIR="${LOG_DIR:-logs/make-runs}"
RETRIES="${RETRIES:-1}"
RETRY_DELAY="${RETRY_DELAY:-30}"
PROVINCE_DELAY="${PROVINCE_DELAY:-30}"
DEFERRED_PASSES="${DEFERRED_PASSES:-2}"
DEFERRED_DELAY="${DEFERRED_DELAY:-900}"
LOCATIONS="${LOCATIONS:-config/locations.json}"
EXTRA_ARGS="${EXTRA_ARGS:-}"

mkdir -p "$LOG_DIR"
FAILED_FILE="$LOG_DIR/failed-provinces.txt"
: > "$FAILED_FILE"

deferred=()
failed=()
completed=0

run_province() {
    # shellcheck disable=SC2086
    "$PYTHON" research.py discover --province "$1" $EXTRA_ARGS
}

abort_if_fatal() {
    local code="$1" province="$2"
    case "$code" in
        2|130)
            echo
            echo "!!! $province exited $code -- not retryable, stopping the whole batch."
            echo "    2=config error, 130=interrupted"
            if [ ${#deferred[@]} -gt 0 ]; then
                printf '%s\n' "${deferred[@]}" >> "$FAILED_FILE"
            fi
            exit "$code"
            ;;
    esac
}

mapfile -t provinces < <("$PYTHON" -c "
import json
print(chr(10).join(p['name'] for p in json.load(open('$LOCATIONS'))['provinces']))
")
total=${#provinces[@]}
if [ "$total" -eq 0 ]; then
    echo "No provinces found in $LOCATIONS" >&2
    exit 2
fi

echo "########################################################################"
echo "# PASS 1 -- $total province(s)"
echo "########################################################################"

for i in "${!provinces[@]}"; do
    province="${provinces[$i]}"
    echo
    echo "=== [$((i + 1))/$total] $province ==="

    attempt=0
    while :; do
        # Capture with `cmd && code=0 || code=$?`. Using `if cmd; then ...; fi`
        # and reading $? afterwards does not work: POSIX defines a taken-but-
        # empty if as status 0, so the real exit code is lost.
        run_province "$province" && code=0 || code=$?

        if [ "$code" -eq 0 ]; then
            completed=$((completed + 1))
            break
        fi
        abort_if_fatal "$code" "$province"

        if [ "$code" -eq 4 ]; then
            echo "--- $province throttled (exit 4) -- deferring to the end of the batch."
            deferred+=("$province")
            break
        fi

        if [ "$attempt" -ge "$RETRIES" ]; then
            echo "!!! $province still failing after $RETRIES retry/retries (exit $code)."
            failed+=("$province")
            break
        fi
        attempt=$((attempt + 1))
        echo "  crash (exit $code) -- in-place retry $attempt/$RETRIES in ${RETRY_DELAY}s"
        sleep "$RETRY_DELAY"
    done

    if [ $((i + 1)) -lt "$total" ]; then
        sleep "$PROVINCE_DELAY"
    fi
done

pass=0
while [ ${#deferred[@]} -gt 0 ] && [ "$pass" -lt "$DEFERRED_PASSES" ]; do
    pass=$((pass + 1))
    echo
    echo "########################################################################"
    echo "# DEFERRED PASS $pass/$DEFERRED_PASSES -- ${#deferred[@]} throttled province(s)"
    echo "# waiting ${DEFERRED_DELAY}s first, to let the throttle clear"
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
    echo "Listed in $FAILED_FILE. Re-running 'make discover-all' later is cheap:"
    echo "already-resolved usernames are skipped, so a second run only re-attempts"
    echo "what these provinces still owe."
    exit 1
fi

rm -f "$FAILED_FILE"
echo
echo "All $total province(s) completed."
