"""LLM-backed structured extraction for the cleaning stage.

Why this exists. The regex extractors in this package (4,400 lines of them)
read a flyer the way a grep does: a line that looks like a heading becomes a
title ("We Are", "Rejeki"), a slogan becomes the employer ("Weare HIRING!",
"Mampubekerja Dengan Target"), and a flyer that lists three roles gets one
role's duties pasted under all three. Those are not spelling problems; they
are reading-comprehension problems, and the honest fix is a reader. A small
instruction-following model given the caption plus the OCR text answers
"which roles, which employer, whose number" correctly far more often, and it
also repairs the OCR's residual spacing and spelling in the lists it returns.

What it must never do is invent. Every phone number and e-mail the model
returns is checked against the digits that actually occur in the source text
and dropped otherwise; titles go through the same rejection rules as the
regex path; the category must be one of the site's 22; the deadline must be a
plausible date. When the model is unavailable (no key, quota gone, bad JSON)
the caller falls back to the regex path for that record, so a bad day at the
provider degrades quality, never availability.

Providers (src/cleaning/llm_transport.py): Groq's OpenAI-compatible endpoint
for the text models, several in rotation because the per-model free-tier
limits (30 RPM / 8K TPM / 1K RPD as of 2026-09) are small; a 429 cools that
model down and the next one is tried. With ``cleaning.llm.vision`` on, the
flyer image itself goes to a multimodal model first (Gemini, Z.ai GLM-4.6V,
Groq Llama 4 Scout -- src/cleaning/vision.py explains why), the text models
being the fallback. Results are cached on disk keyed by the source text (and
the image bytes on the vision path), so re-cleaning a date costs nothing.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field as dc_field
from pathlib import Path
from typing import Any, Optional, Sequence

from ..utils.text import alpha_only
from . import fields
from .llm_transport import (  # noqa: F401  (re-exported: callers import them from here)
    GeminiTransport, GroqTransport, LLMError, LLMRateLimited, LLMUnavailable, OpenRouterTransport, ZaiTransport, parse_json_object,
    strip_fences,
)
from .vision import ImageInput, cached_images, has_cached_images
from .email import find_emails, normalize_email
from .phone import find_phones, normalize_phone
from .title_filter import hard_rejection_reason

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]

#: Bump when the prompt or the output shape changes: cached answers are keyed
#: on it, so an old prompt's answers are never served for a new one.
PROMPT_VERSION = "v3"  # v3 2026-12-07: duties vs requirements by meaning

#: Tried in this order. Measured 2026-09-07 on a three-role flyer: the two
#: larger models found all three roles with correct categories; the 27B
#: "3.8" found one; the 20B invented a category and dropped a phone digit
#: (which the validation below catches, but it is last for a reason).
DEFAULT_MODELS = (
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
)

#: The vision path, tried before the text models when the flyer image is
#: cached. Free tiers as of 2026-09-10: Gemini flash-lite / flash (Google AI
#: Studio, a daily quota per model), Z.ai's GLM-4.6V-Flash. Groq has no vision
#: model any more (Llama 4 Scout answers 404). Measured on one flyer: Gemini
#: 3.5 flash-lite answered in 2.7 s, GLM-4.6V in 6.5 s.
DEFAULT_VISION_MODELS = (
    "gemini/gemini-3.5-flash-lite",   # 500 requests/day on the free tier (measured 2026-09-10)
    "zai/glm-4.6v-flash",             # 1.8 s when it is not overloaded; no daily quota seen
    "gemini/gemini-3.1-flash-lite",   # 500/day; slow and flaky in the evening (6 s, timeouts)
    "gemini/gemini-3.6-flash",
    "gemini/gemini-3.7-flash",
    "gemini/gemini-3.8-flash",
)
#: Cache key for answers that saw the image: a different prompt, and the
#: image digests are part of the key too.
PROMPT_VERSION_VISION = "v4v"

EDUCATION = ("SMP", "SMA/SMK", "D3", "S1", "S2")
JOB_TYPES = ("Penuh Waktu", "Kontrak", "Magang", "Freelance")

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
#: An aggregator account's own advertising contact in the caption ("paid
#: promote / pasang loker: WA 0838..."). A number found only within this
#: distance after such a cue, and nowhere on the flyer, is not the employer's.
_PROMO_CUE_RE = re.compile(
    r"paid\s*promote|pasang\s*(?:loker|lowongan|iklan)|jasa\s*(?:iklan|promosi|promote)|"
    r"open\s*promote|endorse|promo(?:si)?\s*(?:loker|lowongan)|iklan\s*loker",
    re.IGNORECASE,
)
_PROMO_WINDOW = 160
_MIN_SALARY, _MAX_SALARY = 500_000, 100_000_000


# ---------------------------------------------------------------------------
# Result shape
# ---------------------------------------------------------------------------

@dataclass
class LLMPosition:
    title: str
    category: Optional[str] = None
    duties: list[str] = dc_field(default_factory=list)
    requirements: list[str] = dc_field(default_factory=list)
    benefits: list[str] = dc_field(default_factory=list)
    education: Optional[str] = None
    experience_years_min: Optional[int] = None
    job_type: Optional[str] = None
    salary_min: Optional[int] = None
    salary_max: Optional[int] = None


@dataclass
class LLMExtraction:
    model: str
    company: Optional[str] = None
    positions: list[LLMPosition] = dc_field(default_factory=list)
    whatsapp: list[str] = dc_field(default_factory=list)
    emails: list[str] = dc_field(default_factory=list)
    pic_name: Optional[str] = None
    province: Optional[str] = None
    city: Optional[str] = None
    address: Optional[str] = None
    deadline: Optional[str] = None  # ISO YYYY-MM-DD
    #: What validation dropped or changed, for the debug JSON.
    notes: list[str] = dc_field(default_factory=list)
    #: Vision only: numbers the model read off the image that the OCR text
    #: does not contain -- accepted once a second reader agrees (extract).
    unconfirmed_numbers: list[str] = dc_field(default_factory=list)
    #: Whether the flyer image was part of the input.
    vision: bool = False
    cached: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "LLMExtraction":
        positions = [LLMPosition(**p) for p in data.get("positions") or []]
        rest = {k: v for k, v in data.items() if k != "positions"}
        return cls(positions=positions, **rest)


# ---------------------------------------------------------------------------
# Key + transport
# ---------------------------------------------------------------------------

def load_api_key(env_name: str = "GROQ_API_KEY", env_file: Path | None = None) -> Optional[str]:
    """The key from the environment, else from ``<project>/.env`` (never committed)."""
    value = os.environ.get(env_name)
    if value:
        return value.strip()
    path = env_file or (ROOT / ".env")
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(env_name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    return None


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

def build_system_prompt(categories: list[str], today: _dt.date, *, vision: bool = False) -> str:
    cats = ", ".join(categories)
    if vision:
        lead = (
            "You extract Indonesian job vacancies from one Instagram post. You are shown the flyer "
            "image(s) themselves, then the caption and an OCR transcript of the images as a HINT. The "
            "image is the source of truth: read the employer (a logo counts), the phone numbers, the "
            "lists, and WHICH block belongs to WHICH role from the image and its layout -- items sit "
            "under the role or heading they belong to. The OCR may have misread or merged lines and may "
            "have missed text set in decorative fonts; do not copy its mistakes. Never add facts that "
            "neither the image nor the caption contains.\n"
        )
    else:
        lead = (
            "You extract Indonesian job vacancies from one Instagram post: the caption plus the OCR text "
            "of its flyer image(s). The OCR may have spelling and spacing errors; repair them in what you "
            "return, but never add facts that the text does not contain.\n"
        )
    return (
        lead +
        f"Today is {today.isoformat()}. Reply with ONLY a JSON object of this shape:\n"
        '{"company": string|null, "positions": [{"title": string, "category": string, '
        '"duties": [string], "requirements": [string], "benefits": [string], '
        '"education": "SMP"|"SMA/SMK"|"D3"|"S1"|"S2"|null, "experience_years_min": integer|null, '
        '"job_type": "Penuh Waktu"|"Kontrak"|"Magang"|"Freelance"|null, '
        '"salary_min": integer|null, "salary_max": integer|null}], '
        '"whatsapp": [string], "emails": [string], "pic_name": string|null, '
        '"city": string|null, "province": string|null, "address": string|null, '
        '"deadline": "YYYY-MM-DD"|null}\n'
        "Rules:\n"
        "- One entry in positions per distinct role the post is hiring for. title is the role name "
        "only (e.g. \"Barista\", \"Staff Administrasi\"); never a heading (WE ARE HIRING, LOWONGAN "
        "KERJA, JOIN OUR TEAM), a slogan, a requirement, a place, or the company name. Keep the "
        "flyer's own code if it has one, e.g. \"Kasir (Kode: CA-04)\".\n"
        f"- category must be exactly one of: {cats}.\n"
        "- duties/requirements/benefits: the items written for THAT role (a flyer with several roles "
        "usually has a block per role; do not copy one role's block to another). Short phrases, no "
        "bullet characters, no headings. Empty list when the text says nothing.\n"
        "- duties vs requirements: decide by MEANING, not by the heading the item sits under and not "
        "by its first word. Ask: is this something the person will DO on a working day once hired "
        "(an activity or responsibility of the job)? -> duties. Or is it something the applicant must "
        "already BE, HAVE or BE ABLE TO DO before being hired, or a working condition they must accept? "
        "-> requirements. Examples: \"Bersedia menyiapkan jualan\", \"Bertanggung jawab atas pengiriman "
        "barang\", \"Bekerja serabutan di warung\" are duties (work to be done, even when listed under "
        "KRITERIA/SYARAT). \"Bisa memotong rambut\", \"Mampu mengelola arsip\", \"Menguasai Excel\" are "
        "requirements (a skill they must already have, even though it names an activity); the same "
        "activity written as the job's work (\"Memotong dan menata rambut pelanggan\") is a duty. "
        "\"Bersedia/siap\" + a condition (\"bersedia shift\", \"siap shift malam\", \"bersedia dikontrak\", "
        "\"bersedia ditempatkan di ...\", \"bersedia lembur/menginap\") is a requirement. Traits (jujur, "
        "ramah, teliti), gender, age, education, experience, licence, vehicle, phone and domicile are "
        "requirements. Working hours, days off and salary are neither. When an item is truly both, "
        "put it where the post lists it. Never invent duties from the job title.\n"
        "- company is the business hiring, as named on the flyer or in the caption: a company, a "
        "shop, a clinic, a brand (logo text such as \"Rumah Printing\", or the shop named in the "
        "address line). null only when no business name appears at all. Aggregator accounts that "
        "repost vacancies (@lokerbandung, @infolokerjambi, ...) are never the company.\n"
        "- whatsapp: the EMPLOYER's application contact(s), copied exactly as written (digits, "
        "dashes, spaces as they appear), the main one first. The aggregator account's own numbers "
        "in the caption (next to 'paid promote', 'pasang loker/lowongan/iklan', 'jasa', 'follow') "
        "are not contacts for this vacancy: leave them out. emails likewise. Never invent or "
        "normalise a number. pic_name: the contact person's name if one is written next to a "
        "number, else null.\n"
        "- salary_min/salary_max in rupiah as integers (\"3 juta\" = 3000000; \"UMR\" = null). "
        "experience_years_min: years required, null if fresh graduates are welcome or it is not stated. "
        "Ages (\"usia 18-30 tahun\") are NOT experience.\n"
        "- deadline: the application deadline as a date, resolved against today; null if none is written.\n"
        "- Use null / [] when the text does not say. Output the JSON only."
    )


def source_text(record: dict, max_chars: int = 7000) -> str:
    """Caption plus every OCR slide, the same text the answer is validated against."""
    parts = ["CAPTION:", (record.get("caption") or "").strip() or "(kosong)"]
    slides = record.get("image_ocr_slides") or []
    if slides:
        for i, slide in enumerate(slides, start=1):
            parts += [f"\nIMAGE {i} (OCR):", (slide or "").strip()]
    elif record.get("image_ocr_text"):
        parts += ["\nIMAGE (OCR):", str(record["image_ocr_text"]).strip()]
    text = "\n".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n[dipotong]"
    return text


# ---------------------------------------------------------------------------
# Validation: the model proposes, the source text disposes
# ---------------------------------------------------------------------------

def _as_list(value: Any, limit: int = 15, max_len: int = 220) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = re.sub(r"^\s*[-•·*▪◦●○➤➢‣»>–—]+\s*", "", item).strip()
        text = re.sub(r"\s+", " ", text)
        if not text or len(text) > max_len:
            continue
        key = alpha_only(text)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        digits = re.sub(r"[^\d]", "", value)
        return int(digits) if digits else None
    return None


def _enum(value: Any, allowed: tuple[str, ...]) -> Optional[str]:
    if not isinstance(value, str):
        return None
    wanted = value.strip().lower()
    for option in allowed:
        if option.lower() == wanted:
            return option
    return None


def promo_only_numbers(record: dict) -> set[str]:
    """Numbers that appear only as the aggregator's advertising contact."""
    caption = record.get("caption") or ""
    flyer = set(find_phones(record.get("image_ocr_text")))
    found: set[str] = set()
    for m in _PROMO_CUE_RE.finditer(caption):
        for number in find_phones(caption[m.end(): m.end() + _PROMO_WINDOW]):
            if number not in flyer:
                found.add(number)
    return found


def _digits_close(needle: str, haystack: str, max_distance: int = 2) -> bool:
    """Does a same-length run of ``haystack`` differ from ``needle`` in at
    most ``max_distance`` digits? The OCR reads 8 for B and 0 for O; a
    number the image reader returns that is one or two digits away from
    what the OCR produced is the OCR's mistake, not the model's."""
    n = len(needle)
    if n < 9 or len(haystack) < n:
        return False
    for i in range(len(haystack) - n + 1):
        window = haystack[i:i + n]
        if sum(a != b for a, b in zip(needle, window)) <= max_distance:
            return True
    return False


def validate(raw: dict, record: dict, categories: list[str], *, model: str,
             today: _dt.date, occupations: frozenset[str] = frozenset(),
             vision: bool = False) -> LLMExtraction:
    """Turn the model's JSON into an :class:`LLMExtraction`, dropping anything
    the source text cannot vouch for.

    ``occupations`` are known role words (from keywords.json); a one-word
    title the generic-word rule would refuse ("Crew", "Karyawan") is kept
    when the model says it is the role and the word is a known occupation.

    ``vision`` says the model saw the flyer image: a number one or two digits
    away from the OCR's is then the image's reading, and a number the OCR
    never produced is parked in ``unconfirmed_numbers`` for a second reader.
    """
    src = source_text(record, max_chars=10**7)
    notes: list[str] = []
    out = LLMExtraction(model=model)
    promo = promo_only_numbers(record)

    # -- employer -------------------------------------------------------------
    company = raw.get("company")
    if isinstance(company, str) and company.strip():
        company = re.sub(r"\s+", " ", company).strip(" .,-:;")
        if fields.is_usable_company_name(company):
            out.company = company
        else:
            notes.append(f"company ditolak: {company!r}")

    # -- contacts: must exist in the source, digit for digit -----------------
    src_digits = re.sub(r"\D", "", src.replace("O", "0").replace("o", "0"))
    allowed_phones = {normalize_phone(p) for p in find_phones(src)} - {None}
    for candidate in _as_list(raw.get("whatsapp"), limit=6, max_len=40):
        number = normalize_phone(candidate)
        if number and number in promo:
            notes.append(f"nomor iklan aggregator, bukan pemberi kerja: {candidate!r}")
        elif number and (number in allowed_phones or number[1:] in src_digits):
            if number not in out.whatsapp:
                out.whatsapp.append(number)
        elif number and vision and _digits_close(number[1:], src_digits):
            if number not in out.whatsapp:
                out.whatsapp.append(number)
            notes.append(f"nomor dibaca dari gambar; OCR keliru 1-2 digit: {candidate!r}")
        elif number and vision:
            if number not in out.unconfirmed_numbers:
                out.unconfirmed_numbers.append(number)
        else:
            notes.append(f"nomor tidak ada di sumber: {candidate!r}")
    allowed_emails = set(find_emails(src))
    lowered = src.lower()
    for candidate in _as_list(raw.get("emails"), limit=4, max_len=80):
        email = normalize_email(candidate)
        if email and (email in allowed_emails or candidate.lower() in lowered):
            if email not in out.emails:
                out.emails.append(email)
        else:
            notes.append(f"email tidak ada di sumber: {candidate!r}")

    pic = raw.get("pic_name")
    if isinstance(pic, str):
        pic = re.sub(r"\s+", " ", pic).strip(" .,-:;")
        if 2 <= len(pic) <= 40 and re.fullmatch(r"[A-Za-z][A-Za-z .'-]*", pic) and \
                alpha_only(pic) not in {alpha_only(out.company or ""), "hrd", "hr", "admin", "cp", "contactperson"}:
            out.pic_name = pic
        elif pic:
            notes.append(f"pic ditolak: {pic!r}")

    # -- place / deadline -----------------------------------------------------
    for key in ("province", "city", "address"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            setattr(out, key, re.sub(r"\s+", " ", value).strip()[:160])
    deadline = raw.get("deadline")
    if isinstance(deadline, str) and _ISO_DATE_RE.match(deadline.strip()):
        try:
            day = _dt.date.fromisoformat(deadline.strip())
        except ValueError:
            day = None
        if day and today - _dt.timedelta(days=45) <= day <= today + _dt.timedelta(days=400):
            out.deadline = day.isoformat()
        else:
            notes.append(f"deadline tidak masuk akal: {deadline!r}")

    # -- positions ------------------------------------------------------------
    seen_titles: set[str] = set()
    positions = raw.get("positions")
    if isinstance(positions, dict):
        positions = [positions]
    for item in positions if isinstance(positions, list) else []:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        title_raw = re.sub(r"\s+", " ", title).strip(" .,-:;")
        title = fields._titlecase_role(title_raw)
        reason = hard_rejection_reason(title)
        if reason and reason.startswith("kata umum") and alpha_only(title) in occupations:
            reason = None  # "Crew" is a role when the reader says it is
        if reason:
            notes.append(f"judul ditolak ({reason}): {title_raw!r}")
            continue
        if fields._is_junk_title(title) or len(title) > 80 or len(alpha_only(title)) < 2:
            notes.append(f"judul ditolak: {title_raw!r}")
            continue
        key = alpha_only(title)
        if key in seen_titles:
            continue
        seen_titles.add(key)
        category = item.get("category")
        cat_ok = None
        if isinstance(category, str):
            wanted = alpha_only(category)
            cat_ok = next((c for c in categories if alpha_only(c) == wanted), None)
            if cat_ok is None and category.strip():
                notes.append(f"kategori di luar daftar: {category!r}")
        salary_min = _as_int(item.get("salary_min"))
        salary_max = _as_int(item.get("salary_max"))
        if salary_min is not None and not (_MIN_SALARY <= salary_min <= _MAX_SALARY):
            salary_min = None
        if salary_max is not None and not (_MIN_SALARY <= salary_max <= _MAX_SALARY):
            salary_max = None
        years = _as_int(item.get("experience_years_min"))
        if years is not None and not (0 <= years <= 12):
            years = None
        out.positions.append(LLMPosition(
            title=title,
            category=cat_ok,
            duties=_as_list(item.get("duties")),
            requirements=_as_list(item.get("requirements")),
            benefits=_as_list(item.get("benefits"), limit=10),
            education=_enum(item.get("education"), EDUCATION),
            experience_years_min=years,
            job_type=_enum(item.get("job_type"), JOB_TYPES),
            salary_min=salary_min,
            salary_max=salary_max,
        ))
    out.notes = notes
    return out


# ---------------------------------------------------------------------------
# The extractor: providers, rotation, cache, budget
# ---------------------------------------------------------------------------

#: A model spec is "<provider>/<model>". A spec without a known provider
#: prefix is a Groq model -- which is how every spec was written before
#: there was more than one provider, and Groq's own names carry a slash
#: ("openai/gpt-oss-120b"), so only these prefixes are peeled off.
PROVIDERS = ("groq", "gemini", "zai", "openrouter")
_PROVIDER_KEYS = {"groq": "GROQ_API_KEY", "gemini": "GEMINI_API_KEY", "zai": "ZAI_API_KEY",
                  "openrouter": "OPENROUTER_API_KEY"}


def parse_model(spec: str) -> tuple[str, str]:
    head, sep, rest = spec.partition("/")
    if sep and head in PROVIDERS and rest:
        return head, rest
    return "groq", spec


def _build_transport(provider: str, key: str, timeout: float) -> Any:
    if provider == "gemini":
        return GeminiTransport(key, timeout=timeout)
    if provider == "zai":
        return ZaiTransport(key, timeout=timeout)
    if provider == "openrouter":
        return OpenRouterTransport(key, timeout=timeout)
    return GroqTransport(key, timeout=timeout)


#: The second reader: a different vision model asked only for the numbers
#: printed on the image, to confirm a number the OCR never saw.
_NUMBERS_SYSTEM = "You read phone numbers off images. Reply with ONLY a JSON object."
_NUMBERS_USER = (
    "List EVERY phone / WhatsApp number printed on the image(s), each exactly as written "
    '(digits, spaces and dashes as they appear): {"numbers": [string]} -- [] when there is none.'
)


class LLMExtractor:
    def __init__(self, cfg: dict | None, categories: list[str], *, transport: Any = None,
                 transports: dict[str, Any] | None = None, cache_dir: Path | None = None,
                 today: _dt.date | None = None, api_key: str | None = None, occupations: Any = None):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.models = list(cfg.get("models") or DEFAULT_MODELS)
        self.max_chars = int(cfg.get("max_chars", 7000))
        self.max_tokens = int(cfg.get("max_tokens", 1800))
        self.daily_token_budget = int(cfg.get("daily_token_budget", 700_000))
        self.only_with_phone = bool(cfg.get("only_with_phone", True))
        #: Longest total pause per post when every model is rate limited.
        self.max_wait = float(cfg.get("max_wait_seconds", 90))
        #: Rather than fall to the last (weakest) model at once, wait this
        #: long for a better one to cool down -- Groq's TPM waits are seconds.
        self.prefer_wait = float(cfg.get("prefer_wait_seconds", 20))
        self.categories = list(categories)
        self.occupations = frozenset(alpha_only(o) for o in (occupations or ()) if alpha_only(o))
        self.today = today or _dt.date.today()
        use_cache = bool(cfg.get("cache", True))
        self.cache_dir = (cache_dir or Path(cfg.get("cache_dir") or (ROOT / "data" / "llm"))) if use_cache else None

        # -- vision: the flyer image goes along, to a multimodal model first --
        vcfg = dict(cfg.get("vision") or {})
        self.vision_enabled = bool(vcfg.get("enabled", False))
        self.vision_models = list(vcfg.get("models") or DEFAULT_VISION_MODELS)
        self.vision_max_images = int(vcfg.get("max_images", 3))
        self.vision_max_side = int(vcfg.get("max_side", 1280))
        self.vision_quality = int(vcfg.get("jpeg_quality", 85))
        #: A flyer with four roles and long lists needs more than the text
        #: budget; a reply cut off mid-string is thrown away whole.
        self.vision_max_tokens = int(vcfg.get("max_tokens", 4000))
        #: Gemini answers a flyer in 2-6 s; a call that has not answered in
        #: this long is a stuck one, and the next model should get the post
        #: rather than the run standing still for the text timeout.
        self.vision_timeout = float(vcfg.get("timeout_seconds", 45))
        #: Posts read at the same time (prefetch). One at a time, a slow or
        #: stuck model holds the whole run: job 41 (2026-09-10) made 3.5
        #: posts a minute while waiting on 45 s timeouts. Three in flight
        #: keep the run moving; the providers' rate limits still apply and
        #: the rotation's cooldowns spread the load across them.
        self.workers = int(cfg.get("workers", 1))
        self._prefetched: dict[str, Optional[LLMExtraction]] = {}
        self._lock = threading.Lock()
        #: Send a post the OCR found no number in, when its image is cached:
        #: the number may be printed in a font the OCR could not read.
        self.vision_also_without_phone = bool(vcfg.get("also_without_phone", True))
        #: A number printed where the OCR read nothing is accepted only when
        #: a second vision model reads it too.
        self.confirm_numbers = bool(vcfg.get("confirm_numbers", True))
        image_dir = Path(vcfg.get("image_cache_dir") or (ROOT / "data" / "ocr" / "images"))
        self.image_cache_dir = image_dir if image_dir.is_absolute() else ROOT / image_dir

        timeout = float(cfg.get("timeout_seconds", 90))
        self.transports: dict[str, Any] = dict(transports or {})
        if transport is not None:
            # One scripted transport answering for every provider (tests).
            self.transports.setdefault("*", transport)
        if not self.transports and self.enabled:
            wanted = {parse_model(m)[0] for m in self.models}
            if self.vision_enabled:
                wanted |= {parse_model(m)[0] for m in self.vision_models}
            for provider in sorted(wanted):
                env_name = str(cfg.get("api_key_env", "GROQ_API_KEY")) if provider == "groq" else _PROVIDER_KEYS[provider]
                key = (api_key if provider == "groq" and api_key else None) or load_api_key(env_name)
                if key:
                    self.transports[provider] = _build_transport(
                        provider, key, timeout if provider == "groq" else self.vision_timeout)
                else:
                    log.info("%s: %s tidak ada (env atau .env) -- model %s dilewati",
                             provider, env_name, ", ".join(m for m in self.models + self.vision_models
                                                            if parse_model(m)[0] == provider))
        # Only a spec whose provider has a transport can ever answer.
        self.models = [m for m in self.models if self._transport_for(m) is not None]
        self.vision_models = [m for m in self.vision_models if self._transport_for(m) is not None]
        # 2026-12-07: a model the gold set scored below min_score (config/model_scores.json,
        # scripts/eval_extraction.py --per-model) is never asked. When every model left is
        # resting on a daily quota, the run stops reading ("MODEL KUAT HABIS") and the
        # autopilot waits for the reset, rather than handing posts to a weak model.
        # Keys "vision:<model>" / "text:<model>": one model can serve both ways and score differently.
        self.min_score = float(cfg.get("min_score", 0))
        scores = cfg.get("scores") or {}
        self.weak = [f"{kind}:{m}" for kind, ms in (("vision", self.vision_models), ("text", self.models))
                     for m in ms if scores.get(f"{kind}:{m}", self.min_score) < self.min_score]
        self.models = [m for m in self.models if f"text:{m}" not in self.weak]
        self.vision_models = [m for m in self.vision_models if f"vision:{m}" not in self.weak]
        if self.vision_enabled and not self.vision_models:
            log.info("vision dimatikan: tidak ada model vision yang punya API key")
            self.vision_enabled = False

        self.cooldown: dict[str, float] = {}
        self.stats: dict[str, Any] = {
            "calls": 0, "cache_hits": 0, "failed": 0, "bad_json": 0, "rate_limited": 0,
            "skipped_no_phone": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "budget_stop": False, "models": {},
            "vision_calls": 0, "vision_fallbacks": 0, "numbers_confirmed": 0, "numbers_dropped": 0,
            "transport_errors": 0, "strong_out": False,
        }
        self._system = build_system_prompt(self.categories, self.today)
        self._system_vision = build_system_prompt(self.categories, self.today, vision=True)

    def _transport_for(self, spec: str) -> Any:
        provider, _ = parse_model(spec)
        return self.transports.get(provider) or self.transports.get("*")

    # -- availability ---------------------------------------------------------
    @property
    def available(self) -> bool:
        return (self.enabled and not self.stats["budget_stop"] and not self.stats["strong_out"]
                and bool(self.models or (self.vision_enabled and self.vision_models)))

    @property
    def reason_unavailable(self) -> str:
        if not self.enabled:
            return "dimatikan di settings (cleaning.llm.enabled)"
        if not self.transports:
            return "tidak ada API key (GROQ_API_KEY / GEMINI_API_KEY / ZAI_API_KEY / OPENROUTER_API_KEY di env atau .env)"
        if not (self.models or self.vision_models):
            return "tidak ada model yang penyedianya punya API key"
        if self.stats["budget_stop"]:
            return "budget token harian habis"
        if self.stats["strong_out"]:
            return "semua model yang cukup kuat sedang istirahat (kuota harian)"
        return ""

    def wants(self, record: dict) -> bool:
        """Should this record go to the model at all?"""
        if record.get("post_id") in self._prefetched:
            return True  # already decided and read by prefetch
        if not self.available:
            return False
        if self.only_with_phone and not find_phones(record.get("caption"), record.get("image_ocr_text")):
            if (self.vision_enabled and self.vision_also_without_phone
                    and has_cached_images(record, self.image_cache_dir, max_images=self.vision_max_images)):
                return True  # the image may carry the number the OCR did not
            with self._lock:
                self.stats["skipped_no_phone"] += 1
            return False
        return True

    def prefetch(self, records: Sequence[dict], workers: int | None = None) -> None:
        """Read every record the extractor wants, ``workers`` at a time, so
        :meth:`extract` answers from memory afterwards. A record the model
        could not answer for is remembered as None (regex path)."""
        workers = workers or self.workers
        wanted = [r for r in records if r.get("post_id") and self.wants(r)]
        if workers <= 1 or len(wanted) <= 1:
            return
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for record, result in zip(wanted, pool.map(self.extract, wanted)):
                self._prefetched[record["post_id"]] = result

    # -- cache ----------------------------------------------------------------
    def _cache_path(self, text: str, image_digests: Sequence[str] = ()) -> Optional[Path]:
        if not self.cache_dir:
            return None
        if image_digests:
            key = PROMPT_VERSION_VISION + "|" + text + "|" + ",".join(image_digests)
        else:
            key = PROMPT_VERSION + "|" + text
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.cache_dir / digest[:2] / f"{digest}.json"

    def _read_cache(self, path: Optional[Path]) -> Optional[LLMExtraction]:
        if not (path and path.is_file()):
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            result = LLMExtraction.from_dict(data["extraction"])
        except (OSError, ValueError, KeyError, TypeError):
            return None  # unreadable cache entry: ask again
        result.cached = True
        with self._lock:
            self.stats["cache_hits"] += 1
        return result

    def _write_cache(self, path: Optional[Path], record: dict, model: str, raw: Any,
                     result: LLMExtraction) -> None:
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "prompt_version": PROMPT_VERSION_VISION if result.vision else PROMPT_VERSION,
                "model": model, "post_id": record.get("post_id"), "raw": raw,
                "extraction": result.to_dict(),
            }, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as exc:
            log.debug("could not cache LLM answer: %s", exc)

    # -- main entry -----------------------------------------------------------
    def _images(self, record: dict) -> list[ImageInput]:
        if not self.vision_enabled:
            return []
        return cached_images(record, self.image_cache_dir, max_images=self.vision_max_images,
                             max_side=self.vision_max_side, quality=self.vision_quality)

    def extract(self, record: dict) -> Optional[LLMExtraction]:
        """The validated extraction for one processed record, or None when no
        model could answer. Never raises for a per-record failure.

        With vision on and the flyer in the image cache, a vision model reads
        the image first; when every vision model is unavailable the text
        models read the OCR as before, so the image path only ever adds.
        """
        if record.get("post_id") in self._prefetched:
            return self._prefetched.pop(record["post_id"])
        if not self.available:
            return None
        if self._out_of_strong():
            return None
        user = source_text(record, self.max_chars)
        images = self._images(record)
        vision_path = self._cache_path(user, [im.digest for im in images]) if images else None
        text_path = self._cache_path(user)

        content = model = None
        usage: dict = {}
        used_images: list[ImageInput] = []
        if images:
            cached = self._read_cache(vision_path)
            if cached is not None:
                return cached
            try:
                content, model, usage = self._call(user, models=self.vision_models, images=images,
                                                   system=self._system_vision, max_tokens=self.vision_max_tokens)
                used_images = images
                with self._lock:
                    self.stats["vision_calls"] += 1
            except LLMUnavailable as exc:
                with self._lock:
                    self.stats["vision_fallbacks"] += 1
                log.info("vision tidak tersedia (%s) -- pakai model teks", exc)
        if content is None:
            cached = self._read_cache(text_path)
            if cached is not None:
                return cached
            try:
                content, model, usage = self._call(user, models=self.models, images=(), system=self._system,
                                                   max_tokens=self.max_tokens)
            except LLMUnavailable as exc:
                log.warning("LLM unavailable: %s", exc)
                return None
        try:
            raw = parse_json_object(content)
            if not isinstance(raw, dict):
                raise ValueError("top level is not an object")
        except ValueError as exc:
            with self._lock:
                self.stats["bad_json"] += 1
            log.warning("%s returned unusable JSON: %s", model, exc)
            self._keep_bad_reply(record, model, content)
            return None
        result = validate(raw, record, self.categories, model=model, today=self.today,
                          occupations=self.occupations, vision=bool(used_images))
        result.vision = bool(used_images)
        result.prompt_tokens = int(usage.get("prompt_tokens") or 0)
        result.completion_tokens = int(usage.get("completion_tokens") or 0)
        if used_images and result.unconfirmed_numbers:
            self._confirm_numbers(result, used_images, exclude=model)
        self._write_cache(vision_path if used_images else text_path, record, model, raw, result)
        return result

    #: A cooldown this long is a daily quota, not a busy minute (same line as the "jatah habis" log).
    QUOTA_REST_S = 300

    def _out_of_strong(self) -> bool:
        """True (and remembered) once every usable model rests on a daily quota."""
        if self.stats["strong_out"]:
            return True
        everyone = self.models + (self.vision_models if self.vision_enabled else [])
        soon = time.time() + self.QUOTA_REST_S
        if not everyone or any(self.cooldown.get(m, 0.0) <= soon for m in everyone):
            return False
        with self._lock:
            if not self.stats["strong_out"]:
                self.stats["strong_out"] = True
                log.warning("MODEL KUAT HABIS: semua model%s sedang istirahat; sisa post tanpa AI sampai kuota reset",
                            f" dengan skor >= {self.min_score:g}" if self.weak else "")
        return True

    def _keep_bad_reply(self, record: dict, model: str, content: str) -> None:
        """Save a reply the parser refused, so the reason can be read later
        (a truncated answer, a stray token) instead of guessed at."""
        if not self.cache_dir:
            return
        try:
            path = self.cache_dir / "bad" / f"{record.get('post_id') or 'x'}-{model.split('/')[-1]}.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content or "", encoding="utf-8")
        except OSError:
            pass

    # -- the second reader ----------------------------------------------------
    def _confirm_numbers(self, result: LLMExtraction, images: Sequence[ImageInput], *, exclude: str) -> None:
        """Accept a number the OCR never saw only when another vision model
        reads it off the image too; drop it otherwise, with the reason."""
        readers = [m for m in self.vision_models if m != exclude]
        numbers: Optional[set[str]] = None
        path = None
        if readers and self.confirm_numbers:
            if self.cache_dir:
                digest = hashlib.sha256(("numbers|" + ",".join(im.digest for im in images)).encode("utf-8")).hexdigest()
                path = self.cache_dir / "numbers" / f"{digest}.json"
            if path and path.is_file():
                try:
                    numbers = set(json.loads(path.read_text(encoding="utf-8"))["numbers"])
                except (OSError, ValueError, KeyError, TypeError):
                    numbers = None
            if numbers is None:
                try:
                    content, _model, _usage = self._call(_NUMBERS_USER, models=readers, images=images,
                                                         system=_NUMBERS_SYSTEM, max_tokens=300)
                    raw = parse_json_object(content)
                    numbers = {normalize_phone(str(x)) for x in (raw.get("numbers") or []) if x} - {None}
                    if path:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(json.dumps({"numbers": sorted(numbers)}), encoding="utf-8")
                except (LLMUnavailable, ValueError, AttributeError, TypeError) as exc:
                    log.info("pembaca kedua tidak bisa menjawab: %s", exc)
                    numbers = None
        for number in result.unconfirmed_numbers:
            if numbers and number in numbers:
                if number not in result.whatsapp:
                    result.whatsapp.append(number)
                result.notes.append(f"nomor dibaca dari gambar, dikonfirmasi pembaca kedua: {number}")
                with self._lock:
                    self.stats["numbers_confirmed"] += 1
            else:
                why = "tidak ada pembaca kedua" if numbers is None else "pembaca kedua tidak melihatnya"
                result.notes.append(f"nomor hanya dibaca satu model ({why}), dibuang: {number}")
                with self._lock:
                    self.stats["numbers_dropped"] += 1
        result.unconfirmed_numbers = []

    # -- rotation -------------------------------------------------------------
    def _call(self, user: str, *, models: Sequence[str], images: Sequence[ImageInput], system: str,
              max_tokens: int) -> tuple[str, str, dict]:
        """Ask ``models`` in order of preference; ``(content, model, usage)``.

        A 429 cools that model down for the server's retry-after; an error
        cools it for 30 s so a broken model is not hammered. When only the
        last-resort model is free and a better one is seconds away, wait for
        the better one (``prefer_wait_seconds``). When nothing is free, wait
        for the soonest, up to ``max_wait_seconds`` in total per post.
        """
        models = list(models)
        if not models:
            raise LLMUnavailable("tidak ada model yang bisa dipakai")
        waited = 0.0
        last_resort = models[-1] if len(models) > 1 else None
        extra = {"images": list(images)} if images else {}
        while True:
            now = time.time()
            ready = [m for m in models if self.cooldown.get(m, 0.0) <= now]
            reconsider = False
            for spec in ready:
                if spec == last_resort:
                    # Everything better is cooling down (possibly since a
                    # moment ago, inside this very loop). If one of them is
                    # seconds away, that wait beats a weaker answer.
                    now = time.time()
                    soonest = min(self.cooldown.get(m, 0.0) - now for m in models[:-1])
                    if 0 < soonest <= self.prefer_wait and waited + soonest <= self.max_wait:
                        time.sleep(soonest)
                        waited += soonest
                        reconsider = True
                        break
                _provider, name = parse_model(spec)
                try:
                    content, usage, _headers = self._transport_for(spec).complete(
                        name, system, user, max_tokens=max_tokens, **extra,
                    )
                except LLMRateLimited as exc:
                    with self._lock:
                        self.cooldown[spec] = time.time() + exc.retry_after
                        self.stats["rate_limited"] += 1
                    if exc.retry_after >= 300:
                        # A daily quota, not a busy minute: say so where the
                        # dashboard log shows it, once per such answer.
                        log.warning("%s: jatah habis, istirahat %.0f menit", spec, exc.retry_after / 60)
                    else:
                        log.info("%s", exc)
                    continue
                except LLMError as exc:
                    # A dropped connection (URLError, a socket timeout) is the
                    # network, not the model: a short pause, and after the
                    # first one a quiet log -- a ten-minute outage on
                    # 2026-09-10 wrote 44 warnings for two models.
                    transport = ": URLError" in str(exc) or "Error: The " in str(exc) or "timed out" in str(exc)
                    with self._lock:
                        self.cooldown[spec] = time.time() + (10.0 if transport else 30.0)
                        self.stats["failed"] += 1
                        n = self.stats["transport_errors"] = self.stats.get("transport_errors", 0) + (1 if transport else 0)
                    if transport and n % 10 != 1:
                        log.info("%s", exc)
                    else:
                        log.warning("%s", exc)
                    continue
                with self._lock:
                    self.stats["calls"] += 1
                    self.stats["models"][spec] = self.stats["models"].get(spec, 0) + 1
                    self.stats["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                    self.stats["completion_tokens"] += int(usage.get("completion_tokens") or 0)
                    if self.stats["prompt_tokens"] + self.stats["completion_tokens"] >= self.daily_token_budget:
                        self.stats["budget_stop"] = True
                return content, spec, usage
            if reconsider:
                continue
            now = time.time()
            pending = [self.cooldown[m] - now for m in models if self.cooldown.get(m, 0.0) > now]
            if not pending:
                raise LLMUnavailable("tidak ada model yang bisa menjawab")
            wait = max(0.5, min(pending))
            if waited + wait > self.max_wait:
                raise LLMUnavailable(f"semua model kena rate limit, sudah menunggu {waited:.0f}s")
            time.sleep(wait)
            waited += wait

    # -- reporting ------------------------------------------------------------
    def summary(self) -> str:
        s = self.stats
        models = ", ".join(f"{m.split('/')[-1]}={n}" for m, n in s["models"].items()) or "-"
        vision = ""
        if self.vision_enabled or s["vision_calls"]:
            vision = (f" | vision {s['vision_calls']} (fallback teks {s['vision_fallbacks']}) | "
                      f"nomor dari gambar: {s['numbers_confirmed']} dikonfirmasi, {s['numbers_dropped']} dibuang")
        return (
            f"LLM: {s['calls']} panggilan ({models}) | cache {s['cache_hits']} | "
            f"token {s['prompt_tokens']}+{s['completion_tokens']} | "
            f"rate-limit {s['rate_limited']} | gagal {s['failed']} (jaringan {s['transport_errors']}) | json rusak {s['bad_json']} | "
            f"lewat (tanpa telepon) {s['skipped_no_phone']}"
            + vision
            + (" | BUDGET HABIS" if s["budget_stop"] else "")
            + (" | MODEL KUAT HABIS" if s["strong_out"] else "")
        )
