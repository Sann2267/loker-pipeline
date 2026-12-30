#!/usr/bin/env bash
# Clean one scrape day end to end: LLM passes until the token budget holds,
# then -- if any post fell back to the text models -- wait for Google's
# free-tier reset and re-clean with vision.
#
#   scripts/clean_all.sh 2026-11-30
#
# The reset is midnight America/Los_Angeles, which is 14:00 WIB in summer
# (PDT) and 15:00 WIB in winter (PST). The hand-written run scripts in
# data/runs/ had 14:05 hard-coded; on 2026-12-02 that started the vision
# re-run 57 minutes early and 81 posts fell back again. The hour is now
# computed by src.cleaning.llm_transport.seconds_until_pacific_midnight,
# the same function the extractor uses to cool an exhausted Gemini model.
#
# PYTHON overrides the interpreter; DEFER=0 skips the wait (re-run vision now).
set -u
cd "$(dirname "$0")/.."
D="${1:?usage: scripts/clean_all.sh YYYY-MM-DD}"
PY="${PYTHON:-.venv/bin/python}"
export PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1
S="data/logs/pipeline-$D.log"
mkdir -p data/logs

clean_passes() {   # $1 = tag; up to 4 passes while the daily token budget stops a pass early
  for pass in 1 2 3 4; do
    C="data/logs/clean-$D.$1$pass.log"
    echo "MULAI clean $1 pass $pass $(date '+%F %T')" >> "$S"
    echo "MULAI $(date '+%F %T')" > "$C"
    "$PY" -m src clean --date "$D" >> "$C" 2>&1
    echo "EXITCODE=$? $(date '+%F %T')" >> "$C"
    grep -q "BUDGET HABIS" "$C" || break
  done
}

clean_passes pass
if grep -hqE "fallback teks [1-9]" data/logs/clean-$D.pass*.log; then
  if [ "${DEFER:-1}" != 0 ]; then
    wait_s=$("$PY" -c "from src.cleaning.llm_transport import seconds_until_pacific_midnight as s; print(int(s()))")
    echo "ADA FALLBACK TEKS -> tunggu reset Gemini $(date -d "+${wait_s} seconds" '+%F %T') untuk vision" >> "$S"
    sleep "$wait_s"
  fi
  [ -d "data/clean/$D.before-vision-rerun" ] || cp -r "data/clean/$D" "data/clean/$D.before-vision-rerun"
  clean_passes vision
  grep -hqE "fallback teks [1-9]" data/logs/clean-$D.vision*.log && echo "MASIH ADA FALLBACK TEKS setelah vision" >> "$S"
fi
echo "SEMUA SELESAI $(date '+%F %T')" >> "$S"
