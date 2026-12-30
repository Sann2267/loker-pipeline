"""Reopen WhatsApp chats the operator missed (first message overwritten by the
follow-up, or left as a draft): first message, then the follow-up GAP seconds
later, then the next number.

    python scripts/resend_wa.py 6281516081310 628996912337 [--gap 45]

The text comes from out/wa-queue.json (the queue the send was made from), so
run it before the next `build` drops already-sent numbers from that file.
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.wa_confirm import FOLLOWUP_TEXT, QUEUE_PATH, _open, chat_url  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phones", nargs="+")
    ap.add_argument("--gap", type=int, default=45)
    args = ap.parse_args()
    queue = {q["phone"]: q for q in json.loads(QUEUE_PATH.read_text(encoding="utf-8"))}
    for i, raw in enumerate(args.phones):
        phone = "".join(ch for ch in raw if ch.isdigit())
        q = queue.get(phone)
        if not q:
            print(f"{phone}: tidak ada di {QUEUE_PATH.name}, dilewati")
            continue
        print(f"buka ulang +{phone}  {q['company_name']}", flush=True)
        _open(chat_url(phone, q["message"]))
        time.sleep(args.gap)
        _open(chat_url(phone, FOLLOWUP_TEXT))
        if i < len(args.phones) - 1:
            time.sleep(args.gap)
    print("selesai")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
