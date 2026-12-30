"""Confirmation messages to the employers behind the vacancies on portal.example,
sent through WhatsApp -- by hand, one keypress each, never by a bot.

The marketer list at ``/marketer/jobs`` carries, per vacancy, the PIC's
WhatsApp number (the one the flyer printed, validated at cleaning time),
the preview link, and the login the site made for the employer; portal's
own "Message" button composes the text from those (``copyJobUrl`` in the
page). This module builds the same text for every vacancy still waiting
for review, groups vacancies by number so one employer gets one message,
and opens each chat with the text already typed -- in WhatsApp Web
(``web.whatsapp.com/send``) or the desktop app (``whatsapp://send``) --
for the operator to press Send. A short second message follows in the
same chat (``FOLLOWUP_TEXT``): the first is long and people stop reading
before "gratis". What was sent is recorded in ``out/wa-sent.json`` so a
number is never messaged twice.

The risk of a bot. Driving WhatsApp Web with Playwright to send messages
is unauthorised automation under WhatsApp's terms; accounts that do it get
limited, then banned, and the ban is on the phone number, not on the
linked device. The operator already hit a limit at about 52 messages in
one day (2026-09-09). Until 2026-12 a person pressed Send in every chat.
On 2026-12-04 the operator chose to automate it anyway (``--channel
playwright``, see ``wa_web``) on a number made for the marketer, inside
the same daily cap, with a random 60-120 s pause between chats. Bulk
sending with a real API is the WhatsApp Business Platform (Cloud API)
with an approved template -- a different number and a Meta business
account.

    python -m src.wa_confirm build                 # queue -> out/wa-queue.json
    python -m src.wa_confirm send --limit 30       # open chats one by one
    python -m src.wa_confirm send --channel playwright --delay 60 --delay-max 120 --until 16:00
    python -m src.wa_confirm login                 # scan the QR for --channel playwright
    python -m src.wa_confirm test 0812xxxxxxxx     # one message to your own number (playwright)
    python -m src.wa_confirm status
"""
from __future__ import annotations

import argparse
import datetime as _dt
import html
import json
import logging
import os
import random
import re
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from .existing import JOBS_URL, last_page
from .wa_rank import Ranker

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "out"
QUEUE_PATH = OUT_DIR / "wa-queue.json"
SENT_PATH = OUT_DIR / "wa-sent.json"
#: Vacancies posted to portal that must never be confirmed over WhatsApp
#: (e.g. uploaded only to meet the posting quota): [{source_url, title}, ...].
SKIP_PATH = OUT_DIR / "wa-skip.json"
ALLOW_PATH = OUT_DIR / "wa-allow.json"   # same format: vacancies the operator checked by hand and cleared
#: The Chrome profile WhatsApp Web stays logged in with (--channel playwright).
PROFILE_DIR = ROOT / "wa-profile"

#: The operator's day. The daily cap and "today" follow WIB also on the VPS,
#: whose clock runs on US Pacific time. Indonesia has no daylight saving.
WIB = _dt.timezone(_dt.timedelta(hours=7), "WIB")


def _now() -> _dt.datetime:
    return _dt.datetime.now(WIB)

BASE_URL = "https://portal.example"
#: The name portal's page puts in the message (MARKETER_NAME in copyJobUrl).
DEFAULT_MARKETER_NAME = "Tim Portal"
#: Messages per calendar day before `send` refuses to open more chats.
#: Measured ceilings on this number: ~52 on 2026-09-09, but only 34 on
#: 2026-09-11 -- WhatsApp's limit tightens as unanswered outbound messages
#: pile up, so the safe figure falls rather than rises with use.
DEFAULT_DAILY_CAP = 25
#: Seconds between two chats -- a person's pace, not a script's.
DEFAULT_DELAY = 45
#: Seconds between the main message and its follow-up in the same chat. The
#: follow-up link REPLACES whatever is still in the composer, so the first
#: message has to be sent before this runs out.
DEFAULT_FOLLOWUP_DELAY = 20
#: Only vacancies whose Instagram post is at most this many days old are
#: messaged. An employer asked about a month-old opening has long filled it
#: (2026-10-08: a batch went out for posts from 8-10 September because every
#: fresher number had been used up). A post whose age cannot be read is
#: left out too. 0 turns the limit off.
DEFAULT_MAX_AGE_DAYS = 14

#: A second, separate message, sent right after the first. The first one
#: carries the links and the login and is long; the operator found that
#: people stop reading before "gratis" and ask whether it costs anything
#: (2026-09-15). This one says the three things that matter and nothing
#: else, and asks for a one-word answer. WhatsApp markdown: *bold*.
FOLLOWUP_TEXT = """*Sebagai catatan tambahan:*
1.  Kami hanya meminta *izin* untuk *menayangkan ulang* (cross-post) loker yang sudah kakak bagikan secara publik ke website kami.
2.  100% gratis, layanan ini *gratis* tanpa biaya apa pun dengan tujuan untuk *membantu memperluas jangkauan pencari kerja.*
3.  *Tidak ada* kontrak kerja atau dokumen ribet, Kakak cukup merespons *"berkenan" atau "tidak"* saja. Jika berkenan, kami siap langsung bantu aktifkan lokernya.
Terima kasih banyak, Kak!"""

# ---------------------------------------------------------------------------
# The marketer list
# ---------------------------------------------------------------------------

_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_DIV_RE = re.compile(r"<div[^>]*>(.*?)</div>", re.S)
_ATTR = {
    "preview_url": re.compile(r'data-url="([^"]+)"'),
    "source_url": re.compile(r'data-source="([^"]*)"'),
    "login_email": re.compile(r'data-login-email="([^"]*)"'),
    "login_pass": re.compile(r'data-login-pass="([^"]*)"'),
    "status_code": re.compile(r'data-status="([^"]*)"'),
}
_JOB_ID_RE = re.compile(r'name="job_id"\s+value="(\d+)"')
_UUID_RE = re.compile(r"job-edit\?uuid=([0-9a-f-]+)")
_PHONE_RE = re.compile(r"wa\.me/(\+?[\d\s.-]+)")
_DATE_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})\b")
_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "mei": 5, "jun": 6, "jul": 7, "aug": 8, "agu": 8,
           "agt": 8, "sep": 9, "oct": 10, "okt": 10, "nov": 11, "dec": 12, "des": 12}


def _text(fragment: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", fragment)).split())


def parse_date(text: str) -> Optional[_dt.date]:
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group(2)[:3].lower())
    if not month:
        return None
    try:
        return _dt.date(int(m.group(3)), month, int(m.group(1)))
    except ValueError:
        return None


def parse_row(row_html: str) -> Optional[dict]:
    """One marketer-list row -> its fields, or None for a header/odd row."""
    if "copy-url-btn" not in row_html:
        return None
    cells = _TD_RE.findall(row_html)
    if len(cells) < 4:
        return None
    no_text = _text(cells[0])
    lowongan, pic = cells[1], cells[2]
    divs = [_text(d) for d in _DIV_RE.findall(lowongan)]
    divs = [d for d in divs if d]
    pic_divs = [_text(d) for d in _DIV_RE.findall(pic)]
    pic_divs = [d for d in pic_divs if d]
    phone = _PHONE_RE.search(pic)
    row = {
        "no": int(no_text) if no_text.isdigit() else None,
        "job_id": (_JOB_ID_RE.search(row_html) or [None, None])[1],
        "uuid": (_UUID_RE.search(row_html) or [None, None])[1],
        "title": divs[0] if divs else "",
        "company_name": divs[1] if len(divs) > 1 else "",
        "location": divs[2] if len(divs) > 2 else "",
        "entered": (parse_date(lowongan) or _dt.date.min).isoformat(),
        "pic_name": pic_divs[0] if pic_divs else "",
        "pic_email": next((d for d in pic_divs if "@" in d), ""),
        "phone_raw": phone.group(1).strip() if phone else "",
        "status_text": _text(cells[3].split("<div", 1)[0]) if len(cells) > 3 else "",
    }
    for key, rx in _ATTR.items():
        m = rx.search(row_html)
        row[key] = html.unescape(m.group(1)) if m else ""
    return row


def parse_rows(page_html: str) -> list[dict]:
    rows = []
    for row_html in _ROW_RE.findall(page_html):
        parsed = parse_row(row_html)
        if parsed:
            rows.append(parsed)
    return rows


def fetch_rows(session: Any, timeout: float = 30.0, max_pages: int = 200) -> list[dict]:
    """Every vacancy on the account, with the fields the message needs."""
    first = session.get(JOBS_URL, timeout=timeout)
    if first.status_code != 200 or "/marketer/login" in str(first.url):
        raise RuntimeError(f"cannot read {JOBS_URL} (HTTP {first.status_code})")
    total_pages = min(last_page(first.text), max_pages)
    rows = parse_rows(first.text)
    log.info("page 1/%d: %d vacancies", total_pages, len(rows))
    for page in range(2, total_pages + 1):
        response = session.get(f"{JOBS_URL}?page={page}", timeout=timeout)
        if response.status_code != 200:
            log.warning("page %d returned HTTP %d, stopping", page, response.status_code)
            break
        found = parse_rows(response.text)
        if not found:
            break
        rows.extend(found)
    return rows


# ---------------------------------------------------------------------------
# Numbers and the message
# ---------------------------------------------------------------------------

_MOBILE_PREFIXES = frozenset(
    "811 812 813 814 815 816 817 818 819 821 822 823 828 831 832 833 838 "
    "851 852 853 855 856 857 858 859 868 877 878 881 882 883 884 885 886 887 "
    "888 889 895 896 897 898 899".split())


def _is_mobile(national: str) -> bool:
    """Assigned operator prefix and not a template number such as 81234567890
    (copied from a caption's "Contoh: ... 081234567890") -- both came back
    "tidak terdaftar di WhatsApp" on 2026-11-11."""
    tail = national[1:]
    placeholder = "1234567" in tail
    return national[:3] in _MOBILE_PREFIXES and not placeholder


def to_e164(raw: str | None) -> Optional[str]:
    """An Indonesian mobile number as WhatsApp wants it: 62 + national number,
    digits only. Anything that is not a mobile number comes back None."""
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("62"):
        national = digits[2:]
    elif digits.startswith("0"):
        national = digits[1:]
    elif digits.startswith("8"):
        national = digits
    else:
        return None
    if not national.startswith("8") or not 9 <= len(national) <= 13:
        return None
    if not _is_mobile(national):
        return None
    return "62" + national


def marketer_name_from_env(env_path: Path | None = None) -> str:
    """PORTAL_MARKETER_NAME from the environment, else from .env, else the neutral default."""
    if os.environ.get("PORTAL_MARKETER_NAME"):
        return os.environ["PORTAL_MARKETER_NAME"]
    path = env_path or Path(__file__).resolve().parents[1] / ".env"
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
        key, _, value = line.partition("=")
        if key.strip() == "PORTAL_MARKETER_NAME" and value.strip():
            return value.strip().strip("\"'")
    return DEFAULT_MARKETER_NAME


def compose(rows: list[dict], marketer_name: str = DEFAULT_MARKETER_NAME) -> str:
    """The text portal's own "Message" button would copy, for one employer.

    Several vacancies of the same employer share one message: every
    preview link is listed, and the source posts are named together. The
    wording is copyJobUrl's, word for word.
    """
    sources = []
    for r in rows:
        if r.get("source_url") and r["source_url"] not in sources:
            sources.append(r["source_url"])
    previews = [r["preview_url"] for r in rows if r.get("preview_url")]
    first = rows[0]
    akun = ""
    if first.get("login_email"):
        akun = (
            "Untuk melihat dan mengelola lowongan dari sisi pemilik perusahaan, Kakak dapat login melalui:\n\n"
            f"{BASE_URL}/mobile/company/login\n\n"
            f"Username : {first['login_email']}\n"
            f"Password : {first.get('login_pass', '')}\n\n"
        )
    return (
        f"Halo Kak, perkenalkan saya {marketer_name} dari portal.example\n\n"
        f"Kami ingin izin menampilkan lowongan kerja yang Kakak bagikan di {', '.join(sources)} ke website "
        "portal.example. Layanan ini gratis agar lowongan Kakak bisa menjangkau lebih banyak pencari kerja.\n\n"
        "Preview lowongannya:\n" + "\n".join(previews) + "\n\n"
        + akun
        + "Apabila Kakak berkenan, kami siap membantu mempublikasikan lowongan tersebut di portal.example.\n\n"
        "Jika ada pertanyaan, jangan ragu menghubungi kami. Terima kasih atas waktu dan perhatiannya 🙏"
    )


def chat_url(phone: str, text: str, channel: str = "web") -> str:
    """A click-to-chat link that opens the conversation with the text typed."""
    encoded = quote(text, safe="")
    if channel == "desktop":
        return f"whatsapp://send?phone={phone}&text={encoded}"
    if channel == "wame":
        return f"https://wa.me/{phone}?text={encoded}"
    return f"https://web.whatsapp.com/send?phone={phone}&text={encoded}"


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------

_SHORTCODE_RE = re.compile(r"instagram\.com/(?:[^/]+/)?(?:p|reel|tv)/([A-Za-z0-9_-]+)")
_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
#: Instagram media ids carry their creation time in the top bits:
#: ``(id >> 23)`` is milliseconds since this epoch. Checked against 500
#: scraped posts: 92% within 2 minutes of published_at, nearly all of the
#: rest within a day (scheduled/draft posts are stamped at upload).
_IG_EPOCH_MS = 1314220021721


def posted_at(source_url: str | None) -> Optional[str]:
    """When the source Instagram post was created, read off its shortcode --
    the marketer list only has the day the vacancy was ENTERED on portal."""
    m = _SHORTCODE_RE.search(source_url or "")
    if not m:
        return None
    media_id = 0
    for ch in m.group(1)[:11]:          # longer codes are private-post suffixes
        media_id = media_id * 64 + _SHORTCODE_ALPHABET.index(ch)
    ms = (media_id >> 23) + _IG_EPOCH_MS
    try:
        return _dt.datetime.fromtimestamp(ms / 1000, _dt.timezone(_dt.timedelta(hours=7))).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def too_old(source_url: str | None, max_age_days: int, today: _dt.date | None = None) -> Optional[str]:
    """Why a vacancy is too old to message, or None when it is fresh enough."""
    if not max_age_days:
        return None
    posted = posted_at(source_url)
    if not posted:
        return "umur loker tidak diketahui (tanpa link Instagram)"
    today = today or _now().date()
    age = (today - _dt.date.fromisoformat(posted[:10])).days
    if age > max_age_days:
        return f"loker lebih dari {max_age_days} hari"
    return None


def _newest_source(entry: dict) -> Optional[str]:
    """A queue entry's freshest Instagram link, read back out of its message
    -- the only place a queue entry keeps the source links."""
    urls = _SHORTCODE_RE.finditer(entry.get("message") or "")
    stamped = [(posted_at(m.group(0)) or "", m.group(0)) for m in urls]
    return max(stamped)[1] if stamped else None


def _newest_first_key(r: dict) -> tuple:
    """Newest vacancy first: the post date, then the day it was entered, then
    the job id (portal numbers them in order)."""
    job_id = r.get("job_id") or ""
    return (posted_at(r.get("source_url")) or "", r.get("entered", ""),
            int(job_id) if job_id.isdigit() else -1)

def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def skip_key(source_url: str | None, title: str | None) -> tuple[str, str]:
    """Same vacancy across the marketer list and a pick file: post + title."""
    m = _SHORTCODE_RE.search(source_url or "")
    return (m.group(1) if m else (source_url or "")), (title or "").strip().lower()


def load_skip(path: Path = SKIP_PATH) -> set[tuple[str, str]]:
    try:
        return {skip_key(e.get("source_url"), e.get("title"))
                for e in json.loads(path.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return set()


def load_sent(path: Path = SENT_PATH) -> list[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


#: A record whose number turned out not to be on WhatsApp: kept so the
#: number is never queued again, but no message ever left for it.
NOT_ON_WHATSAPP = "tidak-terdaftar"


def sent_today(sent: list[dict], today: _dt.date | None = None) -> int:
    """Messages that actually went out today -- what the daily cap counts."""
    today = today or _now().date()
    return sum(1 for s in sent
               if str(s.get("sent_at", ""))[:10] == today.isoformat() and s.get("channel") != NOT_ON_WHATSAPP)


def build_queue(rows: list[dict], *, statuses: tuple[str, ...] = ("PENDING",), since: _dt.date | None = None,
                rows_range: tuple[int, int] | None = None, sent: list[dict] | None = None,
                marketer_name: str = DEFAULT_MARKETER_NAME, max_age_days: int = DEFAULT_MAX_AGE_DAYS,
                today: _dt.date | None = None,
                skip: set[tuple[str, str]] | None = None,
                allow: set[tuple[str, str]] | None = None,
                ranker=None) -> tuple[list[dict], list[dict]]:
    """``(queue, skipped)``: one entry per employer number.

    A vacancy is queued when its status is in ``statuses`` (PENDING =
    "Menunggu Review"), it was entered on or after ``since``, and its row
    number on the marketer list falls inside ``rows_range`` -- the operator
    works through that list by eye ("page 18, no. 240-270"), so the window
    is expressed the same way. Numbers
    already in the sent record are left out. A number that appears under
    more than one employer is skipped too: that is an agency or an
    aggregator, and the message names a company -- the wrong one would be
    the wrong person.
    """
    sent_phones = {s.get("phone") for s in (sent or [])}
    skipped: list[dict] = []
    groups: dict[str, list[dict]] = {}
    for row in rows:
        why = None
        if row.get("status_code") not in statuses:
            why = f"status {row.get('status_code') or row.get('status_text')}"
        elif skip and skip_key(row.get("source_url"), row.get("title")) in skip:
            why = "dikecualikan dari konfirmasi WA (wa-skip.json)"
        elif since and row.get("entered", "") < since.isoformat():
            why = f"masuk sebelum {since.isoformat()}"
        elif rows_range and not (rows_range[0] <= (row.get("no") or -1) <= rows_range[1]):
            why = f"di luar baris {rows_range[0]}-{rows_range[1]}"
        else:
            why = too_old(row.get("source_url"), max_age_days, today)
        phone = to_e164(row.get("phone_raw"))
        if why is None and not phone:
            why = f"nomor tidak valid: {row.get('phone_raw')!r}"
        if why is None and ranker is not None:
            # wa_rank: freshness + completeness + safety. A vacancy that asks
            # the applicant for money is never confirmed over WhatsApp.
            row = {**row, "_rank": ranker.score(row.get("source_url"), row.get("title"),
                                                posted_at(row.get("source_url")))}
            if row["_rank"]["safety"] == "risky":
                why = "risiko penipuan: " + "; ".join(row["_rank"]["safety_reasons"])
            elif (getattr(ranker, "phone_spread", None) and (spread := ranker.phone_spread(phone))
                  and skip_key(row.get("source_url"), row.get("title")) not in (allow or set())):
                why = "risiko penipuan (cek manual): " + spread
        if why:
            skipped.append({**row, "why": why})
            continue
        groups.setdefault(phone, []).append(row)

    queue: list[dict] = []
    newest: dict[str, tuple] = {}
    for phone, items in groups.items():
        companies = {_squash(r["company_name"]) for r in items}
        if len(companies) > 1:
            for r in items:
                skipped.append({**r, "why": "nomor dipakai lebih dari satu perusahaan (agen/aggregator?)"})
            continue
        if phone in sent_phones:
            for r in items:
                skipped.append({**r, "why": "sudah pernah dikirimi"})
            continue
        items.sort(key=_newest_first_key, reverse=True)
        newest[phone] = _newest_first_key(items[0])
        queue.append({
            "phone": phone,
            "no": min((r.get("no") or 10**6) for r in items),
            "company_name": items[0]["company_name"],
            "titles": [r["title"] for r in items],
            "job_ids": [r["job_id"] for r in items],
            "entered": items[0]["entered"],
            "posted": posted_at(items[0].get("source_url")) or "",
            "location": items[0].get("location", ""),
            "message": compose(items, marketer_name),
        })
        ranks = [r["_rank"] for r in items if "_rank" in r]
        if ranks:
            order = {"ok": 0, "check": 1}
            queue[-1].update({
                "priority": max(x["priority"] for x in ranks),
                "quality": max((x["quality"] for x in ranks if x["quality"] is not None), default=None),
                "safety": max((x["safety"] for x in ranks), key=order.get),
                "safety_reasons": sorted({m for x in ranks for m in x["safety_reasons"]}),
            })
    # Following the list by row number when a window was asked for, newest
    # first otherwise.
    if rows_range:
        queue.sort(key=lambda q: q["no"], reverse=True)
    else:
        # The newest vacancy first, by when its post went up (2026-10-06:
        # the operator wants the freshest openings messaged first). This was
        # (entered, company_name), which inside one entry day read as Z-A.
        queue.sort(key=lambda q: newest[q["phone"]], reverse=True)
        if ranker is not None:
            # 2026-11-03: the operator asked for the newest, most complete and
            # safest vacancies first -- one priority (wa_rank), newest on ties.
            queue.sort(key=lambda q: q.get("priority", 0), reverse=True)
    return queue, skipped


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def _open(url: str) -> None:
    if os.name == "nt":
        os.startfile(url)  # type: ignore[attr-defined]  # the default browser / the whatsapp: handler
    else:
        webbrowser.open(url)


def cmd_build(args: argparse.Namespace) -> int:
    from .session import login
    session = login()
    rows = fetch_rows(session)
    since = _dt.date.fromisoformat(args.since) if args.since else None
    statuses = tuple(s.strip().upper() for s in args.status.split(",") if s.strip())
    rows_range = None
    if args.rows:
        a, _, b = args.rows.partition("-")
        lo, hi = int(a), int(b or a)
        rows_range = (min(lo, hi), max(lo, hi))
    queue, skipped = build_queue(rows, statuses=statuses, since=since, rows_range=rows_range,
                                 sent=load_sent(), marketer_name=args.name, max_age_days=args.max_age_days,
                                 skip=load_skip(), allow=load_skip(ALLOW_PATH), ranker=None if args.no_rank else Ranker())
    OUT_DIR.mkdir(exist_ok=True)
    QUEUE_PATH.write_text(json.dumps(queue, ensure_ascii=False, indent=1), encoding="utf-8")
    reasons: dict[str, int] = {}
    for s in skipped:
        key = s["why"].split(":")[0]
        reasons[key] = reasons.get(key, 0) + 1
    print(f"lowongan di situs : {len(rows)}")
    print(f"antrean pesan     : {len(queue)} nomor ({sum(len(q['titles']) for q in queue)} lowongan) -> {QUEUE_PATH}")
    print(f"dilewati          : {len(skipped)} " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])))
    flagged = [s for s in skipped if s["why"].startswith("risiko penipuan")]
    if flagged:
        print("\nperlu dicek manual (tidak dikirimi WA; hapus dari situs jika bodong, "
              "atau masukkan ke out/wa-allow.json jika aman):")
        for s in flagged:
            print(f"  no.{s.get('no')}  {s.get('company_name')} -- {s.get('title')}  {s.get('source_url') or ''}\n"
                  f"      {s['why']}")
        print()
    for i, q in enumerate(queue[: args.show], 1):
        rank = (f"P{q['priority']:>5} Q{q['quality'] if q.get('quality') is not None else '?':>2} "
                f"{'!' if q.get('safety') == 'check' else ' '} ") if "priority" in q else ""
        print(f"{i:3d}. {rank}{(q.get('posted') or '')[:10]:<10} no.{q['no']:<4} {q['phone']}  "
              f"{q['company_name'][:32]:<32} {' | '.join(q['titles'])[:52]}")
    if queue and args.show:
        print("\n--- contoh pesan (antrean #1) ---\n" + queue[0]["message"])
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    if not QUEUE_PATH.is_file():
        print(f"belum ada antrean; jalankan: python -m src.wa_confirm build", file=sys.stderr)
        return 2
    queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    sent = load_sent()
    done_phones = {s.get("phone") for s in sent}
    queue = [q for q in queue if q["phone"] not in done_phones]
    # Checked again here: a queue built days ago holds posts that have aged
    # past the limit since. An entry is fresh when its newest post is.
    fresh = [q for q in queue if not too_old(_newest_source(q), args.max_age_days)]
    if len(fresh) < len(queue):
        print(f"{len(queue) - len(fresh)} nomor dilewati: loker lebih dari {args.max_age_days} hari "
              "atau umurnya tidak diketahui.")
    queue = fresh
    if not queue:
        print(f"tidak ada loker {args.max_age_days} hari terakhir yang belum dikirimi; "
              "scrape + upload dulu, lalu build ulang.")
        return 0
    today_count = sent_today(sent)
    room = max(0, args.daily_cap - today_count)
    if room == 0:
        print(f"batas harian {args.daily_cap} sudah tercapai hari ini ({today_count} terkirim); lanjut besok.")
        return 0
    todo = queue[: min(args.limit, room)]
    print(f"{len(todo)} chat akan dibuka (hari ini sudah {today_count}, batas {args.daily_cap}); "
          f"jeda {args.delay} dtk; kanal {args.channel}.")
    if args.channel == "playwright" and not args.dry_run:   # --dry-run: the listing below, nothing sent
        return _send_playwright(args, todo, sent)
    if args.auto:
        print(f"Mode auto: chat berikutnya dibuka tiap {args.delay} dtk. Tekan Kirim di WhatsApp, lalu tutup tab.\n")
    else:
        print("Di tiap chat: pesan sudah terketik -- tekan Kirim di WhatsApp, lalu Enter di sini. "
              "'s' = lewati nomor ini, 'q' = berhenti.\n")
    followup = not args.no_followup
    if followup:
        print(f"Tiap nomor dapat 2 pesan: yang kedua (catatan tambahan) dibuka {args.followup_delay} dtk "
              "setelah yang pertama -- tekan Kirim pesan pertama sebelum itu, atau isinya tertimpa." + chr(10))
    for i, q in enumerate(todo, 1):
        url = chat_url(q["phone"], q["message"], args.channel)
        url2 = chat_url(q["phone"], FOLLOWUP_TEXT, args.channel) if followup else None
        print(f"[{i}/{len(todo)}] {q['company_name']} -- {' | '.join(q['titles'])} -- +{q['phone']}")
        if args.dry_run:
            print("    ", url[:120] + "…")
            if url2:
                print("     +", url2[:120] + "…")
            continue
        _open(url)
        if not args.auto:
            answer = input("    Enter=terkirim  s=lewati  q=berhenti > ").strip().lower()
            if answer == "q":
                break
            if answer == "s":
                continue
        if url2:
            if args.auto:
                for left in range(args.followup_delay, 0, -1):
                    print(f"    pesan ke-2 dalam {left:2d} dtk ", end="\r", flush=True)
                    time.sleep(1)
                print(" " * 32, end="\r")
            _open(url2)
            if not args.auto:
                input("    (catatan tambahan) Enter=terkirim > ")
        sent.append({
            "phone": q["phone"], "company_name": q["company_name"], "titles": q["titles"],
            "job_ids": q["job_ids"], "channel": args.channel, "followup": followup,
            "sent_at": _now().isoformat(timespec="seconds"),
        })
        SENT_PATH.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")
        if i < len(todo):
            for left in range(args.delay, 0, -1):
                print(f"    jeda {left:3d} dtk ", end="\r", flush=True)
                time.sleep(1)
            print(" " * 24, end="\r")
    print(f"\nselesai: hari ini {sent_today(sent)} terkirim; catatan di {SENT_PATH}")
    return 0


def _say_qr(png: bytes = b"") -> None:
    """Each new QR also goes to out/wa-qr.png, which autopilot sends to Telegram."""
    if png:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUT_DIR / "wa-qr.png").write_bytes(png)
    print(f"PERLU LOGIN: WhatsApp Web menampilkan QR -- scan dari HP nomor marketer ({OUT_DIR / 'wa-qr.png'})",
          flush=True)


def _send_playwright(args: argparse.Namespace, todo: list[dict], sent: list[dict]) -> int:
    """Send ``todo`` through WhatsApp Web without a person; 3 = run halted.

    A chat is recorded the moment its main message shows in the chat, before
    the follow-up, so a failure after that never sends the main text twice.
    """
    from .wa_web import WaFailed, WaHalt, WaUntrusted, WhatsAppWeb

    def save() -> None:
        SENT_PATH.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")

    counts = {"terkirim": 0, "tidak_terdaftar": 0, "gagal": 0}
    halt, fails = "", 0
    with WhatsAppWeb(PROFILE_DIR, OUT_DIR) as wa:
        if not wa.login(args.login_wait, on_qr=_say_qr):
            halt = "logout: QR tidak di-scan"
        for i, q in enumerate([] if halt else todo, 1):
            if args.until and _now().strftime("%H:%M") >= args.until:
                print(f"jam kirim habis ({args.until} WIB); sisanya besok.")
                break
            if i > 1:
                time.sleep(random.uniform(args.delay, max(args.delay, args.delay_max or args.delay)))
            print(f"[{i}/{len(todo)}] {q['company_name']} -- {' | '.join(q['titles'])} -- +{q['phone']}", flush=True)
            record = {"phone": q["phone"], "company_name": q["company_name"], "titles": q["titles"],
                      "job_ids": q["job_ids"]}
            try:
                result = wa.send(q["phone"], q["message"])
                if result == "not_on_whatsapp":
                    sent.append({**record, "channel": NOT_ON_WHATSAPP, "sent_at": _now().isoformat(timespec="seconds")})
                    save()
                    counts["tidak_terdaftar"] += 1
                    print("    nomor tidak terdaftar di WhatsApp -- dicatat, tidak dicoba lagi")
                    fails = 0
                    continue
                sent.append({**record, "channel": "playwright", "delivery": result, "followup": False,
                             "sent_at": _now().isoformat(timespec="seconds"),
                             **({"warning": wa.warning} if getattr(wa, "warning", "") else {})})
                save()
                counts["terkirim"] += 1
                fails = 0
                print(f"    terkirim ({result})", flush=True)
                if getattr(wa, "warning", ""):
                    # read by autopilot's WA report: the owner cross-checks the vacancy
                    links = " ".join(dict.fromkeys(re.findall(r"https://\S+", q["message"])))
                    print(f"    PERINGATAN WA: '{wa.warning}' -> Lanjutkan diklik | lokasi: {q.get('location') or '-'} "
                          f"| link: {links}", flush=True)
                if not args.no_followup:
                    time.sleep(random.uniform(5, 15))
                    wa.send(q["phone"], FOLLOWUP_TEXT)
                    sent[-1]["followup"] = True
                    save()
            except WaHalt as exc:
                halt = str(exc)
                wa.screenshot(f"wa-halt-{_now():%Y%m%d-%H%M%S}.png")
                break
            except Exception as exc:  # WaFailed, or a Playwright timeout on WhatsApp's page
                counts["gagal"] += 1
                fails += not isinstance(exc, WaUntrusted)   # a warning on one number says nothing about the page
                wa.screenshot(f"wa-fail-{_now():%Y%m%d-%H%M%S}.png")
                print(f"    GAGAL: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
                if fails >= 3:
                    halt = "3 kali gagal berturut-turut"
                    break
    print(f"RINGKASAN terkirim={counts['terkirim']} tidak_terdaftar={counts['tidak_terdaftar']} "
          f"gagal={counts['gagal']} hari_ini={sent_today(sent)} halt={halt or '-'}", flush=True)
    return 3 if halt else 0


def cmd_login(args: argparse.Namespace) -> int:
    from .wa_web import WhatsAppWeb
    with WhatsAppWeb(PROFILE_DIR, OUT_DIR) as wa:
        ok = wa.login(args.wait, on_qr=_say_qr)
        if ok:
            time.sleep(30)  # the first sync after a scan, before the window closes
    print("LOGIN OK" if ok else "LOGIN GAGAL: QR tidak di-scan", flush=True)
    return 0 if ok else 3


def cmd_test(args: argparse.Namespace) -> int:
    """The first queued message and the follow-up, to the operator's own
    number, exactly as an employer gets them. Recorded nowhere."""
    from .wa_web import WhatsAppWeb
    phone = to_e164(args.to)
    if not phone:
        print(f"nomor tidak valid: {args.to}", flush=True)
        return 2
    queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8")) if QUEUE_PATH.exists() else []
    text = queue[0]["message"] if queue else "Tes WhatsApp otomatis portal (abaikan)."
    with WhatsAppWeb(PROFILE_DIR, OUT_DIR) as wa:
        if not wa.login(0, on_qr=_say_qr):
            print("LOGIN GAGAL: perlu scan QR dulu", flush=True)
            return 3
        result = wa.send(phone, text)
        print(f"TES pesan utama ke +{phone}: {result}", flush=True)
        if result not in ("sent", "pending"):
            return 1
        time.sleep(random.uniform(5, 15))
        print(f"TES pesan lanjutan: {wa.send(phone, FOLLOWUP_TEXT)}", flush=True)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    sent = load_sent()
    invalid = [s for s in sent if s.get("channel") == NOT_ON_WHATSAPP]
    delivered = [s for s in sent if s.get("channel") != NOT_ON_WHATSAPP]
    by_day: dict[str, int] = {}
    for s in delivered:
        day = str(s.get("sent_at", ""))[:10]
        by_day[day] = by_day.get(day, 0) + 1
    print(f"terkirim total {len(delivered)} nomor")
    for day in sorted(by_day):
        print(f"  {day}: {by_day[day]}")
    if invalid:
        print(f"nomor tidak terdaftar di WhatsApp: {len(invalid)} (dilewati selamanya)")
        for s in invalid:
            print(f"  +{s['phone']}  {s['company_name']}")
    if QUEUE_PATH.is_file():
        queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        done = {s.get("phone") for s in sent}
        print(f"antrean tersisa: {sum(1 for q in queue if q['phone'] not in done)} nomor")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m src.wa_confirm", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="read the marketer list and write out/wa-queue.json")
    b.add_argument("--status", default="PENDING", help="comma-separated data-status codes (default PENDING = Menunggu Review)")
    b.add_argument("--since", metavar="YYYY-MM-DD", help="only vacancies entered on or after this date")
    b.add_argument("--no-rank", action="store_true",
                   help="order by post date only, without the quality/safety ranking (wa_rank)")
    b.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS,
                   help=f"only vacancies whose Instagram post is at most N days old (default {DEFAULT_MAX_AGE_DAYS}, 0 = off)")
    b.add_argument("--rows", metavar="A-B", help="only rows A..B of the marketer list, as numbered on the site")
    b.add_argument("--name", default=marketer_name_from_env(),
                   help="the marketer's name in the greeting")
    b.add_argument("--show", type=int, default=10, help="print this many queue entries and the first message")
    b.set_defaults(func=cmd_build)
    s = sub.add_parser("send", help="open the queued chats one by one, text already typed")
    s.add_argument("--limit", type=int, default=DEFAULT_DAILY_CAP)
    s.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS,
                   help=f"skip queue entries whose newest post is older than N days (default {DEFAULT_MAX_AGE_DAYS}, 0 = off)")
    s.add_argument("--daily-cap", type=int, default=DEFAULT_DAILY_CAP)
    s.add_argument("--delay", type=int, default=DEFAULT_DELAY, help="seconds between chats")
    s.add_argument("--delay-max", type=int, default=0,
                   help="with this, the pause is random between --delay and --delay-max seconds (playwright)")
    s.add_argument("--channel", choices=("web", "desktop", "wame", "playwright"), default="web",
                   help="web = WhatsApp Web in the browser (where WhatsApp Business is linked), desktop = the app, "
                        "playwright = WhatsApp Web driven by this program, nobody presses Send")
    s.add_argument("--until", metavar="HH:MM", help="no new chat after this time, WIB (playwright)")
    s.add_argument("--login-wait", type=int, default=600,
                   help="seconds to wait for a QR scan when WhatsApp Web is logged out (playwright)")
    s.add_argument("--dry-run", action="store_true", help="print what would open, open nothing")
    s.add_argument("--auto", action="store_true",
                   help="no prompts: open the next chat every --delay seconds (you press Send in WhatsApp)")
    s.add_argument("--no-followup", action="store_true",
                   help="send only the main message, not the short 'catatan tambahan' after it")
    s.add_argument("--followup-delay", type=int, default=DEFAULT_FOLLOWUP_DELAY,
                   help="seconds between the main message and the follow-up in the same chat")
    s.set_defaults(func=cmd_send)
    lg = sub.add_parser("login", help="open WhatsApp Web (playwright profile) and wait for the QR scan")
    lg.add_argument("--wait", type=int, default=900, help="seconds to wait for the scan")
    lg.set_defaults(func=cmd_login)
    ts = sub.add_parser("test", help="send the first queued message to your own number (playwright profile)")
    ts.add_argument("to", help="your own WhatsApp number, e.g. 0812...")
    ts.set_defaults(func=cmd_test)
    st = sub.add_parser("status", help="what has been sent, per day")
    st.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
