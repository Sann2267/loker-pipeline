#!/usr/bin/env bash
# Laptop side of the weekly run (make weekly): scrape every province for the
# days since the last batch, then hand the batch to the VPS. From there the VPS
# runs it alone (autopilot.py: clean, vision, portal, WhatsApp) and reports on
# Telegram; the laptop may be switched off once the upload is done.
#
#   autopilot/weekly.sh                         scrape <last batch>..today, then upload
#   autopilot/weekly.sh push 2026-12-07         upload an already scraped batch
#   autopilot/weekly.sh push 2026-12-07 --uji   upload as a test: everything but the submit
#
# PYTHON: loker-search's interpreter. VPS: the ssh host (~/.ssh/config "loker", Ubuntu since 2026-12-06).
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
LS="${LS:-$HERE/../loker-search}"
PY="${PYTHON:-$(cd "$LS" && pwd)/.venv/bin/python}"
VPS="${VPS:-loker}"
INBOX='/opt/loker/autopilot/inbox'

push() {   # $1 = batch date, $2 = --uji or nothing
    local d="$1" kind="" tmp
    if ! ssh -o ConnectTimeout=10 "$VPS" "test -d $INBOX"; then
        echo "Autopilot tidak terpasang di '$VPS'; batch $d tetap di laptop. Lanjutkan di sini:" >&2
        echo "  make clean DATE=$d && make preview DATES=$d && make audit" >&2
        return 1
    fi
    [ "${2:-}" = --uji ] && kind=".uji"
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' RETURN
    (cd "$LS" && python3 "$HERE/batch_files.py" "$d" > "$tmp/files" && tar -cf "$tmp/batch.tar" -T "$tmp/files") || return 1
    echo "mengirim batch $d ($(du -h "$tmp/batch.tar" | cut -f1), $(wc -l < "$tmp/files") file) ke VPS..."
    # Uploaded under .part and renamed when complete: the VPS never opens half a file.
    scp -q "$tmp/batch.tar" "$VPS:$INBOX/batch-$d$kind.tar.part" &&
        ssh "$VPS" "mv $INBOX/batch-$d$kind.tar.part $INBOX/batch-$d$kind.tar" || return 1
    echo "batch $d sudah di VPS. Selanjutnya otomatis; pantau lewat Telegram (/status)."
}

if [ "${1:-}" = push ]; then
    push "${2:?tanggal batch, mis. 2026-12-07}" "${3:-}"
    exit
fi

start="$(ls "$LS/data/processed" | grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' | sort | tail -1)"
end="$(TZ=Asia/Jakarta date +%F)"
if [ -z "$start" ] || [ ! "$start" \< "$end" ]; then
    echo "batch terakhir $start; tidak ada hari baru untuk di-scrape" >&2
    exit 1
fi
cd "$LS" || exit 1
# OCR must work before hours of scraping: a missing engine (onnxruntime) once failed every image silently.
if ! "$PY" -c "import onnxruntime, rapidocr" 2>/dev/null; then
    echo "BERHENTI: OCR tidak siap di $PY (onnxruntime/rapidocr). Pasang: $PY -m pip install -r requirements.txt" >&2
    exit 1
fi
mkdir -p data/logs
echo "scrape $start .. $end (semua provinsi; log: loker-search/data/logs/scrape-$start..$end.log)"
# Same settings as the hand-run batches of November (data/runs/run-*.sh).
PYTHON="$PY" DATE_ARGS="scrape --start-date $start --end-date $end" DEFERRED_DELAY=1200 DEFERRED_PASSES=3 \
    bash scripts/scrape_all.sh >> "data/logs/scrape-$start..$end.log" 2>&1
echo "scrape selesai (exit $?)"
n="$("$PY" -c "import json,glob;print(sum(len(json.load(open(f)).get('records') or []) for f in glob.glob('data/processed/$end/*.json')))" 2>/dev/null)"
if [ "${n:-0}" -eq 0 ]; then
    echo "BERHENTI: 0 record di data/processed/$end" >&2
    exit 1
fi
echo "$n record di data/processed/$end"
push "$end"
