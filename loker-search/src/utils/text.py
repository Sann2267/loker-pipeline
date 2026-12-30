"""Text normalisation shared by every extractor.

Instagram captions and OCR output are messy in specific, repeatable ways:
stylised unicode fonts (𝙇𝙊𝙆𝙀𝙍), emoji used as bullets, zero-width joiners,
and — for OCR specifically — missing spaces between words
(``·Membuatkonsepdankontenkreatif``). Normalising once, here, keeps that
knowledge out of the individual extractors.
"""

from __future__ import annotations

import re
import unicodedata

# Mathematical alphanumeric symbols etc. fold to ASCII under NFKC. Emoji do not,
# so they are stripped separately when we want plain text.
_EMOJI_RANGES = (
    "\U0001F300-\U0001FAFF"   # symbols & pictographs, emoticons, extended
    "\U00002600-\U000027BF"   # misc symbols + dingbats
    "\U0001F1E6-\U0001F1FF"   # regional indicators
    "\U00002190-\U000021FF"   # arrows
    "\U00002B00-\U00002BFF"
    "\U0000FE00-\U0000FE0F"   # variation selectors
    "\U0001F900-\U0001F9FF"
    "\U00002700-\U000027BF"
)
_EMOJI_RE = re.compile(f"[{_EMOJI_RANGES}‍​️]")
_WS_RE = re.compile(r"[ \t ]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_HASHTAG_RE = re.compile(r"#([A-Za-z0-9_À-ɏ][\wÀ-ɏ]*)", re.UNICODE)
# The lookbehind keeps the domain of an email address out of the mention list —
# "kirim ke hrd@gmail.com" was yielding a mention of "gmail.com".
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])@([A-Za-z0-9._]{1,30})")
# Splits CamelCase / lowerUPPER boundaries so "#LokerCimahi" -> "loker cimahi".
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])")


def fold_unicode(text: str) -> str:
    """NFKC-fold stylised unicode letters back to plain ASCII-ish letters.

    ``𝙇𝙊𝙒𝙊𝙉𝙂𝘼𝙉 𝙆𝙀𝙍𝙅𝘼`` → ``LOWONGAN KERJA``. Real accounts do this constantly
    and an un-folded caption silently fails every keyword match.
    """
    if not text:
        return ""
    return unicodedata.normalize("NFKC", text)


def strip_emoji(text: str) -> str:
    return _EMOJI_RE.sub(" ", text or "")


def normalize(text: str | None, *, keep_newlines: bool = True) -> str:
    """Canonical form used for keyword matching: folded, de-emoji'd, lowercased.

    Punctuation is preserved — the section/salary extractors need ``:`` and
    ``-`` — but whitespace is collapsed.
    """
    if not text:
        return ""
    out = strip_emoji(fold_unicode(text)).lower()
    out = out.replace("\r\n", "\n").replace("\r", "\n")
    out = _WS_RE.sub(" ", out)
    if keep_newlines:
        out = _MULTI_NL_RE.sub("\n\n", out)
        out = "\n".join(line.strip() for line in out.split("\n"))
    else:
        out = out.replace("\n", " ")
        out = _WS_RE.sub(" ", out)
    return out.strip()


def alpha_only(text: str | None) -> str:
    """Punctuation-free, single-spaced text for word-boundary alias matching."""
    if not text:
        return ""
    out = _PUNCT_RE.sub(" ", normalize(text, keep_newlines=False))
    return _WS_RE.sub(" ", out).strip()


def extract_hashtags(text: str | None) -> list[str]:
    """Hashtags in original case, de-duplicated, order preserved."""
    if not text:
        return []
    seen: dict[str, None] = {}
    for tag in _HASHTAG_RE.findall(fold_unicode(text)):
        seen.setdefault(tag, None)
    return list(seen.keys())


def extract_mentions(text: str | None) -> list[str]:
    if not text:
        return []
    seen: dict[str, None] = {}
    for m in _MENTION_RE.findall(fold_unicode(text)):
        seen.setdefault(m.rstrip("."), None)
    return list(seen.keys())


def split_hashtag(tag: str) -> str:
    """``LokerCimahiSelatan`` → ``loker cimahi selatan``.

    Hashtags carry the strongest location signal on job posts but they are
    concatenated, so they must be split before alias matching. Handles both
    CamelCase and underscore/digit separators.
    """
    if not tag:
        return ""
    spaced = _CAMEL_RE.sub(" ", tag.replace("_", " "))
    return _WS_RE.sub(" ", spaced).strip().lower()


def hashtags_as_text(tags: list[str]) -> str:
    """All hashtags split and joined — the text the location matcher searches."""
    return " ".join(split_hashtag(t) for t in tags)


def repair_ocr_spacing(text: str | None, *, use_vocabulary: bool = True) -> str:
    """Best-effort re-spacing of OCR output that lost its word breaks.

    RapidOCR reliably drops spaces inside dense flyer text
    (``Produksifoto&video``) because the only recognition model it ships is the
    Chinese one, and Chinese is written without spaces.

    Two passes, cheapest first:

    1. **Shape rules** — a lowercase→uppercase boundary, a letter↔digit
       boundary, and after punctuation. Confident signals only; aggressive
       splitting would corrupt Indonesian words.
    2. **Vocabulary** — :func:`src.utils.wordsplit.respace` splits what is left
       (``pendidikanminimalsma``) but only when *every* piece is a known word,
       so an unrecognised run is returned untouched rather than mangled.

    The result is used ONLY for matching and structured parsing. The unmodified
    OCR string is what gets stored in ``image_ocr_text``.
    """
    if not text:
        return ""
    # Case boundary — but only after a run of 2+ lowercase letters. Requiring
    # the run stops "SMA/sMK" becoming "SMA/s MK" while still splitting
    # "untukMediaSosial".
    out = re.sub(r"(?<=[a-z]{2})(?=[A-Z])", " ", text)
    # Letter/digit boundary — only after a run of 3+ letters, so "maks27tahun"
    # splits but qualification codes like "D3", "S1", "SMK2" survive intact.
    out = re.sub(r"(?<=[A-Za-z]{3})(?=\d)", " ", out)
    out = re.sub(r"(?<=\d)(?=[A-Za-z]{3})", " ", out)
    # After sentence punctuation, and before an opening bracket.
    out = re.sub(r"(?<=[,;:!?)\]])(?=[A-Za-z0-9])", " ", out)
    out = re.sub(r"(?<=[A-Za-z]{2})\.(?=[A-Z][a-z])", ". ", out)
    out = re.sub(r"(?<=[A-Za-z0-9])(?=[(\[])", " ", out)
    out = _WS_RE.sub(" ", out)

    if use_vocabulary:
        # Imported here rather than at module scope: this module is imported by
        # every extractor, and the vocabulary is only needed on OCR text.
        from .wordsplit import respace

        out = _WS_RE.sub(" ", respace(out))
    return out


def truncate(text: str | None, limit: int = 120) -> str:
    if not text:
        return ""
    one_line = text.replace("\n", " ⏎ ")
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def clean_field(text: str | None, *, max_len: int | None = None) -> str | None:
    """Tidy an extracted field value, returning ``None`` rather than an empty string.

    Never invent content: if what survives cleaning is empty, the field is null.
    """
    if not text:
        return None
    out = fold_unicode(text).strip()
    out = _WS_RE.sub(" ", out.replace("\r", ""))
    out = out.strip(" \t\n:-–—•·*|,")
    out = _MULTI_NL_RE.sub("\n\n", out)
    if not out or not any(ch.isalnum() for ch in out):
        return None
    if max_len and len(out) > max_len:
        out = out[:max_len].rsplit(" ", 1)[0] + "…"
    return out
