"""Order of the WhatsApp confirmation queue: newest, most complete and safest
vacancies first; vacancies that look like a scam are not messaged at all.

Three signals per vacancy, combined into one ``priority`` (0-100):

* freshness -- days since the Instagram post (posted_at), 0-14 -> 50..0 points.
  A two-week-old opening is usually filled; the operator wants the newest.
* quality   -- portal-autofill's own completeness score (mapping.quality_score,
  0-19: requirements, duties, a real company, benefit, category, region, PIC,
  e-mail, salary), read back from the newest out/preview-*.json -> 0..40 points.
* safety    -- read from the post's own caption + flyer text in loker-search's
  data/processed. ``risky`` (asks the applicant for money) is left out of the
  queue; ``check`` (MLM-style "modal / penghasilan tambahan", Telegram-only,
  overseas placement agencies) is pushed down by 25 points; an explicit
  "tidak dipungut biaya" or a company-domain e-mail adds 10.

Calibrated 2026-11-03 on 2,615 job posts: "biaya" and "transfer" appear far
more often inside ANTI-scam warnings ("hindari transfer uang", "jika ada yang
meminta biaya administrasi, laporkan") than in real demands, so a money word
only counts when an amount follows it and no warning word sits around it.
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import re
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "out"
PROCESSED_ROOT = ROOT.parent / "loker-search" / "data" / "processed"

_SHORTCODE_RE = re.compile(r"instagram\.com/(?:[^/]+/)?(?:p|reel|tv)/([A-Za-z0-9_-]+)")

_MONEY_ASK_RE = re.compile(
    r"(biaya|uang)\s*(pendaftaran|administrasi|admin|seragam|pelatihan|training|tes|test|medical|"
    r"jaminan|deposit|pengurusan|pemberkasan)|deposit|transfer\s+(ke\s+)?(rekening|rek)|uang\s+muka",
    re.I)
_AMOUNT_RE = re.compile(r"rp\.?\s*\d|\d{2,3}[.,]\d{3}|\d+\s*(rb|ribu|k|jt|juta)\b", re.I)
#: Words that turn a money mention into a warning or a denial, not a demand.
_WARNING_RE = re.compile(
    r"tidak|tdk|tanpa|bebas|gratis|free|jangan|hindari|waspada|hati|penipuan|laporkan|lapor|"
    r"bukan|tak\s|takkan|menemukan|mengatasnamakan|oknum|jika|apabila|bila", re.I)
_NO_FEE_RE = re.compile(
    r"(tidak|tanpa|tdk|free|gratis|bebas)[^\n]{0,25}(dipungut|biaya|pungutan)|tidak\s+dipungut", re.I)
_CHECK_RES = (
    ("gaya MLM / modal", re.compile(
        # "penghasilan tambahan" alone is how ordinary part-time ads talk
        # (Jari Maniss, Sejuta Jiwa); only with a capital/partner pitch is it MLM.
        r"tanpa\s+modal|modal\s+kumpul|passive\s+income|bisnis\s+online|\bmlm\b|"
        r"join\s+(member|reseller)|(cari|butuh)\s+(reseller|downline)|"
        r"penghasilan\s+tambahan[^\n]{0,80}(mitra|modal|member|reseller)", re.I)),
    ("hanya lewat Telegram", re.compile(r"t\.me/|(via|lewat|di)\s+telegram|grup\s+telegram", re.I)),
    ("agen kerja luar negeri", re.compile(
        r"kerja\s+(ke|di)\s+luar\s+negeri|magang\s+(ke\s+|di\s+)?(jepang|korea|taiwan)|\bpmi\b|\btki\b|\btkw\b",
        re.I)),
)
#: Province -> island group. One phone number recruiting on two islands at
#: once is how fake "Admin Online WFH" posts look (2026-11-13: 0823-1307-0099
#: posted as "Graffity Ponsel, Pontianak" and as "Admin WFH, Manado", and was
#: no longer on WhatsApp). Neighbouring provinces (Jateng/DIY, Jabar/Banten)
#: share one group, so a branch hiring across a border is not flagged.
_ISLAND = {}
for _group, _provs in {
    "Sumatera": "Aceh|Sumatera Utara|Sumatera Barat|Riau|Kepulauan Riau|Jambi|Sumatera Selatan|"
                "Bangka Belitung|Kepulauan Bangka Belitung|Bengkulu|Lampung",
    "Jawa-Bali": "DKI Jakarta|Jawa Barat|Banten|Jawa Tengah|DI Yogyakarta|Jawa Timur|Bali",
    "Nusa Tenggara": "Nusa Tenggara Barat|Nusa Tenggara Timur",
    "Kalimantan": "Kalimantan Barat|Kalimantan Tengah|Kalimantan Selatan|Kalimantan Timur|Kalimantan Utara",
    "Sulawesi": "Sulawesi Utara|Gorontalo|Sulawesi Tengah|Sulawesi Barat|Sulawesi Selatan|Sulawesi Tenggara",
    "Maluku-Papua": "Maluku|Maluku Utara|Papua|Papua Barat|Papua Barat Daya|Papua Tengah|"
                    "Papua Pegunungan|Papua Selatan",
}.items():
    for _p in _provs.split("|"):
        _ISLAND[_p.lower()] = _group
_PHONE_IN_TEXT_RE = re.compile(r"(?<![\w+])(?:\+?62|0)[\s.\-()]*8(?:[\s.\-()]*\d){7,12}")
_FREE_MAIL = ("gmail.", "yahoo.", "hotmail.", "outlook.", "ymail.", "icloud.", "live.")


def shortcode(url: str | None) -> str:
    m = _SHORTCODE_RE.search(url or "")
    return m.group(1) if m else (url or "")


def safety(text: str, email: str = "") -> tuple[str, list[str], bool]:
    """``(level, reasons, bonus)``: level is ``ok``, ``check`` or ``risky``."""
    t = text or ""
    for m in _MONEY_ASK_RE.finditer(t):
        around = t[max(0, m.start() - 80):m.end() + 60]
        after = t[m.end():m.end() + 50]
        if _AMOUNT_RE.search(after) and not _WARNING_RE.search(around):
            return "risky", [f"minta biaya: \"{t[m.start():m.end() + 40].strip()[:70]}\""], False
    reasons = [name for name, rx in _CHECK_RES if rx.search(t)]
    domain_mail = bool(email) and "@" in email and not any(f in email.lower() for f in _FREE_MAIL)
    bonus = bool(_NO_FEE_RE.search(t)) or domain_mail
    return ("check" if reasons else "ok"), reasons, bonus


def freshness_points(posted_iso: str | None, today: _dt.date) -> float:
    if not posted_iso:
        return 0.0
    age = (today - _dt.date.fromisoformat(posted_iso[:10])).days
    return max(0.0, min(14, 14 - age)) / 14 * 50


class Ranker:
    """Loads the indexes once per queue build; ``score(row)`` per vacancy."""

    def __init__(self, today: _dt.date | None = None, out_dir: Path = OUT_DIR,
                 processed_root: Path = PROCESSED_ROOT, days: int = 21,
                 spread_days: int = 90) -> None:
        self.today = today or _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=7))).date()  # WIB, also on the VPS
        self.quality: dict[tuple[str, str], int] = {}
        self.email: dict[tuple[str, str], str] = {}
        for f in sorted(glob.glob(str(out_dir / "preview-*.json")), key=os.path.getmtime):
            try:
                ready = json.load(open(f, encoding="utf-8")).get("ready") or []
            except (OSError, ValueError):
                continue
            for r in ready:   # newest preview file last, so it wins
                key = (shortcode(r.get("post_url")), (r.get("title") or "").strip().lower())
                self.quality[key] = int(r.get("score") or 0)
                self.email[key] = (r.get("payload") or {}).get("company_email") or ""
        self.text: dict[str, str] = {}
        #: phone (62...) -> {island group: [(shortcode, province, city), ...]}
        self.spread: dict[str, dict[str, list]] = {}
        from .wa_confirm import to_e164   # lazy: wa_confirm imports this module at load
        oldest = (self.today - _dt.timedelta(days=days)).isoformat()
        oldest_spread = (self.today - _dt.timedelta(days=spread_days)).isoformat()
        for d in sorted(glob.glob(str(processed_root / "20*"))):
            if Path(d).name[:10] < oldest_spread:
                continue
            for f in glob.glob(d + "/*.json"):
                try:
                    recs = json.load(open(f, encoding="utf-8")).get("records") or []
                except (OSError, ValueError):
                    continue
                for r in recs:
                    code = shortcode(r.get("post_url"))
                    text = (r.get("caption") or "") + "\n" + (r.get("image_ocr_text") or "")
                    if Path(d).name[:10] >= oldest:
                        self.text[code] = text
                    prov = r.get("province") or r.get("source_account_province") or ""
                    group = _ISLAND.get(prov.strip().lower())
                    if not group:
                        continue
                    for m in _PHONE_IN_TEXT_RE.finditer(text):
                        phone = to_e164(m.group(0))
                        if not phone:
                            continue
                        posts = self.spread.setdefault(phone, {}).setdefault(group, [])
                        if all(p[0] != code for p in posts):
                            posts.append((code, prov, r.get("city") or ""))

    def phone_spread(self, phone: str | None) -> Optional[str]:
        """Why this number looks like a scam recruiter, or None: the same number
        recruits in posts from two or more island groups."""
        groups = self.spread.get(phone or "") or {}
        if len(groups) < 2:
            return None
        where = ", ".join(f"{(posts[0][2] or posts[0][1])} ({g})" for g, posts in sorted(groups.items()))
        return f"nomor sama dipakai loker di {len(groups)} pulau berbeda: {where}"

    def score(self, source_url: str | None, title: str | None, posted_iso: str | None) -> dict:
        key = (shortcode(source_url), (title or "").strip().lower())
        q = self.quality.get(key)
        level, reasons, bonus = safety(self.text.get(key[0], ""), self.email.get(key, ""))
        pts = freshness_points(posted_iso, self.today) + (q if q is not None else 8) / 19 * 40
        pts += 10 if bonus and level == "ok" else 0
        pts -= 25 if level == "check" else 0
        return {"priority": round(max(0.0, pts), 1), "quality": q, "safety": level,
                "safety_reasons": reasons}
