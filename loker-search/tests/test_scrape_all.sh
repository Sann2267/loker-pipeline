#!/usr/bin/env bash
#
# Drives scripts/scrape_all.sh against a fake scraper that returns known exit
# codes, so the batch logic is verified without touching the network.
#
# Run:  bash tests/test_scrape_all.sh
#
# Not part of the pytest suite: this exercises shell control flow, and running
# it through pytest would only add a subprocess wrapper around what is already
# a shell script.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

pass_count=0
fail_count=0

check() {
    local label="$1" expected="$2" actual="$3"
    if [ "$expected" = "$actual" ]; then
        echo "  PASS  $label"
        pass_count=$((pass_count + 1))
    else
        echo "  FAIL  $label"
        echo "          expected: $expected"
        echo "          actual  : $actual"
        fail_count=$((fail_count + 1))
    fi
}

# A locations.json with five provinces, so a run is quick to read.
cat > "$WORK/locations.json" <<'JSON'
{"provinces": [
  {"name": "Aceh"}, {"name": "Bali"}, {"name": "Banten"},
  {"name": "Jambi"}, {"name": "Papua"}
]}
JSON

# Fake `python`. Handles the `-c` province-enumeration call with the real
# interpreter, and maps `-m src --province X` onto a scripted exit code.
cat > "$WORK/fakepython" <<'SH'
#!/usr/bin/env bash
if [ "${1:-}" = "-c" ]; then exec /usr/bin/env python3 "$@"; fi
province=""
while [ $# -gt 0 ]; do
    if [ "$1" = "--province" ]; then province="$2"; fi
    shift
done
echo "    (fake scrape of $province)"
state="$FAKE_STATE_DIR/$(echo "$province" | tr -d ' /')"
count=0
[ -f "$state" ] && count=$(cat "$state")
count=$((count + 1))
echo "$count" > "$state"
rule="$(eval echo "\${FAKE_$(echo "$province" | tr -d ' /' | tr '[:lower:]' '[:upper:]'):-0}")"
case "$rule" in
    throttle_then_ok) if [ "$count" -ge 2 ]; then exit 0; else exit 4; fi ;;
    always_throttle)  exit 4 ;;
    crash_then_ok)    if [ "$count" -ge 2 ]; then exit 0; else exit 1; fi ;;
    always_crash)     exit 1 ;;
    shape_change)     exit 3 ;;
    *)                exit 0 ;;
esac
SH
chmod +x "$WORK/fakepython"

run_script() {
    mkdir -p "$WORK/state" && rm -f "$WORK/state"/*
    # `env` rather than a bare prefix: a quoted "$@" holding VAR=value is not
    # re-parsed by bash as an assignment, it is taken as the command name.
    env FAKE_STATE_DIR="$WORK/state" \
        PYTHON="$WORK/fakepython" \
        LOCATIONS="$WORK/locations.json" \
        LOG_DIR="$WORK/logs" \
        RETRIES=1 RETRY_DELAY=0 PROVINCE_DELAY=0 \
        DEFERRED_PASSES=2 DEFERRED_DELAY=0 \
        "$@" bash "$ROOT/scripts/scrape_all.sh" 2>&1
}

echo "=== 1. all provinces succeed ==="
out=$(run_script); code=$?
check "exit code 0" "0" "$code"
check "reports 5/5 completed" "1" "$(echo "$out" | grep -c 'completed          : 5/5')"
check "no failed-provinces file" "0" "$([ -f "$WORK/logs/failed-provinces.txt" ] && echo 1 || echo 0)"

echo
echo "=== 2. a throttled province (exit 4) is DEFERRED, not retried in place ==="
out=$(run_script FAKE_BANTEN=throttle_then_ok); code=$?
check "exit code 0 (recovered on the deferred pass)" "0" "$code"
check "announced the deferral" "1" "$(echo "$out" | grep -c 'Banten throttled (exit 4) — deferring')"
check "ran a deferred pass" "1" "$(echo "$out" | grep -c 'DEFERRED PASS 1/2')"
check "Banten was NOT retried during pass 1" "1" \
    "$(echo "$out" | sed -n '/PASS 1/,/DEFERRED PASS/p' | grep -c '(fake scrape of Banten)')"
check "all 5 eventually completed" "1" "$(echo "$out" | grep -c 'completed          : 5/5')"

echo
echo "=== 3. a permanently throttled province exhausts the deferred passes ==="
out=$(run_script FAKE_BANTEN=always_throttle); code=$?
check "exit code 1 (batch incomplete)" "1" "$code"
check "used both deferred passes" "1" "$(echo "$out" | grep -c 'DEFERRED PASS 2/2')"
check "reported as still throttled" "1" "$(echo "$out" | grep -c 'still throttled    : 1')"
check "recorded in failed-provinces.txt" "Banten" "$(cat "$WORK/logs/failed-provinces.txt")"
check "other 4 still completed" "1" "$(echo "$out" | grep -c 'completed          : 4/5')"

echo
echo "=== 4. a crash (exit 1) IS retried in place, unlike a throttle ==="
out=$(run_script FAKE_BALI=crash_then_ok); code=$?
check "exit code 0" "0" "$code"
check "retried in place" "1" "$(echo "$out" | grep -c 'in-place retry 1/1')"
check "no deferred pass needed" "0" "$(echo "$out" | grep -c 'DEFERRED PASS')"

echo
echo "=== 5. exit 3 (payload shape changed) aborts the whole batch ==="
out=$(run_script FAKE_BALI=shape_change); code=$?
check "exit code 3 propagated" "3" "$code"
check "said it was aborting" "1" "$(echo "$out" | grep -c 'stopping the whole batch')"
check "did NOT continue to Banten" "0" "$(echo "$out" | grep -c '(fake scrape of Banten)')"

echo
echo "=== 6. throttled + crashed provinces are reported separately ==="
out=$(run_script FAKE_BANTEN=always_throttle FAKE_PAPUA=always_crash); code=$?
check "exit code 1" "1" "$code"
check "1 still throttled" "1" "$(echo "$out" | grep -c 'still throttled    : 1')"
check "1 crashed" "1" "$(echo "$out" | grep -c 'failed (crash)     : 1')"

echo
echo "=== 7. make scrape-all's OWN default values reach the script clean ==="
# Every test above invokes scripts/scrape_all.sh directly with every numeric
# knob overridden by hand, which never exercises the Makefile's own `?=`
# defaults. That gap is exactly how a real bug shipped: `PROVINCE_DELAY ?= 20
# # seconds between provinces` set the value to "20   " (trailing spaces kept
# up to the comment, since GNU Make does not trim whitespace before an inline
# `#`), and `sleep "$PROVINCE_DELAY"` failed with "invalid time interval" on
# every single province of a live run before this test existed.
#
# `make -n` (dry run) prints the recipe with all substitutions applied but
# runs nothing, so this checks the exact defect — whitespace inside the
# quoted value — in a fraction of a second instead of sitting through the
# real default delays end to end.
recipe="$(cd "$ROOT" && make -n scrape-all)"
for var in RETRIES RETRY_DELAY PROVINCE_DELAY DEFERRED_PASSES DEFERRED_DELAY; do
    value="$(echo "$recipe" | grep -oE "${var}='[^']*'" | sed -E "s/^${var}='(.*)'\$/\1/")"
    check "$var has no leading/trailing whitespace (was '$value')" "$value" "$(echo "$value" | xargs)"
done

echo
echo "========================================"
echo "  passed: $pass_count   failed: $fail_count"
echo "========================================"
[ "$fail_count" -eq 0 ]
