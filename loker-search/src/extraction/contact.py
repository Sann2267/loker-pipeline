"""Contact-channel extraction from caption and OCR text.

Returns a structured dict rather than a flat string, because a vacancy usually
lists several channels and downstream consumers want them separated:

    {"emails": [...], "phones": [...], "whatsapp": [...], "urls": [...],
     "raw_phones": [...]}

Indonesian phone numbers are normalised to ``+62…`` for matching/dedup, but the
number exactly as written is preserved in ``raw_phones`` — a scraper that only
keeps its own reformatting has destroyed the source data.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from ..utils.text import fold_unicode

log = logging.getLogger(__name__)


class ContactExtractor:
    def __init__(self, keywords: dict):
        pats = keywords.get("contact_patterns", {}) or {}
        self.re_email = re.compile(pats.get("email", r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"))
        self.re_phone = re.compile(pats.get("phone_id", r"(?:\+?62|0)[\s.\-]?8[1-9][\s.\-]?\d{2,3}[\s.\-]?\d{3,4}[\s.\-]?\d{3,5}"))
        self.re_wa = re.compile(pats.get("whatsapp_link", r"(?:https?://)?(?:wa\.me|api\.whatsapp\.com/send|chat\.whatsapp\.com)/[^\s)\]\"']+"), re.I)
        self.re_url = re.compile(pats.get("url", r"https?://[^\s)\]\"']+"))
        self.wa_context = [c.lower() for c in pats.get("whatsapp_context", ["wa", "whatsapp"])]

    @staticmethod
    def normalize_phone(raw: str) -> Optional[str]:
        """``0822-8850-5756`` / ``+62 822 8850 5756`` → ``+6282288505756``."""
        digits = re.sub(r"[^\d+]", "", raw)
        if digits.startswith("+62"):
            body = digits[3:]
        elif digits.startswith("62"):
            body = digits[2:]
        elif digits.startswith("0"):
            body = digits[1:]
        else:
            return None
        body = re.sub(r"\D", "", body)
        # Indonesian mobile numbers: leading 8, 9-13 digits total after the 0/62.
        if not body.startswith("8") or not (9 <= len(body) <= 13):
            return None
        return "+62" + body

    def extract(self, *texts: str | None) -> Optional[dict[str, Any]]:
        """Harvest every channel from the given texts. ``None`` when nothing found."""
        emails: list[str] = []
        phones: list[str] = []
        raw_phones: list[str] = []
        whatsapp: list[str] = []
        urls: list[str] = []

        for text in texts:
            if not text:
                continue
            # Match on the text AS WRITTEN. The OCR space-repair pass must not
            # run here: it inserts a break after '.' and between letters and
            # digits, which shreds exactly the tokens we are looking for
            # ("gmail.com" -> "gmail. com", "wa.me/62812" -> "wa. me/62 812").
            body = fold_unicode(text)

            for match in self.re_email.findall(body):
                cleaned = match.strip().strip(".,;:").lower()
                if cleaned not in emails:
                    emails.append(cleaned)

            for match in self.re_wa.findall(body):
                link = match if match.startswith("http") else "https://" + match
                if link not in whatsapp:
                    whatsapp.append(link)

            for match in self.re_phone.findall(body):
                raw = match.strip()
                normalized = self.normalize_phone(raw)
                if raw not in raw_phones:
                    raw_phones.append(raw)
                if normalized and normalized not in phones:
                    phones.append(normalized)

            for match in self.re_url.findall(body):
                cleaned = match.rstrip(".,);]")
                if "wa.me" in cleaned or "whatsapp.com" in cleaned:
                    continue  # already captured as a WhatsApp channel
                if cleaned not in urls:
                    urls.append(cleaned)

        if not any([emails, phones, whatsapp, urls]):
            return None

        out: dict[str, Any] = {}
        if emails:
            out["emails"] = emails
        if phones:
            out["phones"] = phones
        if raw_phones:
            out["raw_phones"] = raw_phones
        if whatsapp:
            out["whatsapp"] = whatsapp
        if urls:
            out["urls"] = urls
        return out

    @staticmethod
    def summarize(contact: dict[str, Any] | None) -> Optional[str]:
        """One-line human-readable rendering, for the CSV export."""
        if not contact:
            return None
        parts: list[str] = []
        for key in ("emails", "phones", "whatsapp", "urls"):
            for value in contact.get(key, [])[:3]:
                parts.append(value)
        return " | ".join(parts) if parts else None
