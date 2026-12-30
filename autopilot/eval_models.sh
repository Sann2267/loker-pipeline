#!/usr/bin/env bash
# Score every AI model of the clean on the gold set, then report to Telegram.
# Started by the bot's /eval (systemd loker-eval.service, so it survives the bot) or by hand:
#   systemctl start loker-eval.service
# Writes loker-search/config/model_scores.json (read by the next clean: a model under min_score is skipped).
# Costs quota (24 posts per model, vision + text): it refuses while a clean is running, so they never compete.
cd /opt/loker/loker-search || exit 1
PY=/opt/loker/venv/bin/python
NOTIFY="$PY /opt/loker/autopilot/autopilot.py notify"
LOG=/opt/loker/autopilot/logs/eval-models-$(TZ=WIB-7 date +%F-%H%M).log
if pgrep -f -- "-m src clean" >/dev/null; then
  $NOTIFY "📏 Eval tidak aku jalankan: clean sedang jalan dan kuota AI-nya dipakai bersama. Coba lagi setelah clean selesai, ya."
  exit 0
fi
$NOTIFY "📏 Eval model mulai (24 post uji per model, ±20-40 menit). Hasilnya aku kirim ke sini."
TZ=WIB-7 $PY scripts/eval_extraction.py --gold eval/gold-2026-09-06.json --per-model > "$LOG" 2>&1
rc=$?
list=$($PY - <<'EOF'
import json
d = json.load(open("config/model_scores.json"))["scores"]
for k, v in sorted(d.items(), key=lambda kv: -(kv[1].get("score") or 0)):
    rin = v.get("rincian")
    print(f"{v.get('score')}  {k}  (benar penuh {v.get('fully_correct')}/{v.get('posts')}"
          + (f", tugas/syarat {rin}%" if rin is not None else "") + (f"; {v['note']}" if v.get("note") else "") + ")")
EOF
)
$NOTIFY "📏 Skor model AI (24 post uji, 0-100; clean tanpa AI = 68.5)$([ $rc -ne 0 ] && echo " — eval berhenti dengan kode $rc"):
$list
Detail per post: $LOG"
