"""Orchestration: one province's processed JSON → clean / review / debug rows.

This module owns the decisions the individual extractors (``fields.py``,
``phone.py``, ``dates_id.py``, ``taxonomy.py``) do not make on their own:
which of a post's extracted titles become separate output rows, whether a row
is complete enough for direct data entry, whether two rows are the same
vacancy reposted twice, and — the one case the spec asks to drop rather than
flag — whether a post is aggregator filler with no vacancy content at all.

Nothing here touches the network or writes to ``data/processed/``; it only
reads an already-scraped payload and returns in-memory results for a caller
(``python -m src.cleaning.main``) to render to disk.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field as dc_field
from typing import Any, Optional

from ..extraction.caption import CaptionExtractor
from ..extraction.contact import ContactExtractor
from ..extraction.location import LocationDetector
from ..utils.text import alpha_only
from . import dates_id, fields
from .description import extract_blocks
from .email import pick_email
from .llm import LLMExtraction, LLMExtractor, LLMPosition
from .phone import pick_phone
from .pic import extract_pic_name
from .taxonomy import TaxonomyMatcher

# Recycled aggregator boilerplate. Two-plus hits, combined with zero
# extractable title and zero occupation-term hit anywhere in the post, is the
# only pattern this module drops silently — everything else incomplete goes
# to review instead.
_AGGREGATOR_BOILERPLATE = (
    "cuma di @", "wajiblapor", "yuk bantu sesama", "jangan lupa share",
)


@dataclass
class CleanRecord:
    # -- the 8 fields the entry form needs --------------------------------
    sumber_url: str
    perusahaan: Optional[str]
    no_telepon: Optional[str]
    email: Optional[str]
    judul_pekerjaan: str
    pic_name: Optional[str]
    pengalaman: Optional[str]
    domisili: Optional[str]
    alamat: Optional[str]
    deadline: Optional[str]  # DD-MM-YYYY
    kategori: str
    subkategori: str
    # The Deskripsi field on the entry form is filled from a fixed five-section
    # template (docs/DESKRIPSI.MD), so its parts stay separate here and are
    # assembled by deskripsi_template(). Persyaratan is its own form field.
    # Lists rather than one blob so the renderer controls presentation and the
    # debug JSON stays machine-readable.
    benefit: list[str] = dc_field(default_factory=list)
    tugas: list[str] = dc_field(default_factory=list)
    lokasi: list[str] = dc_field(default_factory=list)
    kontak: list[str] = dc_field(default_factory=list)
    persyaratan: list[str] = dc_field(default_factory=list)
    berkas: list[str] = dc_field(default_factory=list)
    informasi_tambahan: list[str] = dc_field(default_factory=list)
    email_spares: list[str] = dc_field(default_factory=list)
    # -- audit / routing metadata, not part of the entry-ready 8 ----------
    post_id: Optional[str] = None
    account_username: Optional[str] = None
    published_at_local: Optional[str] = None
    phone_spares: list[str] = dc_field(default_factory=list)
    match_method: str = "fallback"
    match_score: float = 0.0
    deadline_source: str = ""
    expired: bool = False
    status: str = "review"  # "clean" | "review"
    review_reasons: list[str] = dc_field(default_factory=list)
    dedup_key: Optional[str] = None
    position_index: int = 1  # 1-based index within its source post, for multi-position splits
    # -- structured values the LLM extractor adds (None on the regex path) --
    pendidikan: Optional[str] = None      # SMP | SMA/SMK | D3 | S1 | S2
    tipe_pekerjaan: Optional[str] = None  # Penuh Waktu | Kontrak | Magang | Freelance
    gaji_min: Optional[int] = None
    gaji_max: Optional[int] = None
    #: "regex", or "llm:<model>" when the model's reading was used.
    extractor: str = "regex"
    #: What the LLM validation dropped, so a reviewer can see why a field is empty.
    llm_notes: list[str] = dc_field(default_factory=list)

    def deskripsi_template(self) -> str:
        """The Deskripsi field exactly as it goes into the entry form.

        The five fixed sections are always present, empty ones rendered as
        "-", because the operator pastes this straight in and a missing
        heading is harder to spot than an obviously empty one. Items carry no
        bullet marker -- the form applies its own list styling
        (docs/DESKRIPSI.MD).

        Berkas and Informasi Tambahan are the exception: they are OMITTED
        when empty rather than printed as "-". Most flyers name no documents
        and leave nothing unclassified, so printing them always would add two
        empty headings to almost every listing.

        Contact Person is last, always -- it is the one thing a reader
        scrolls to the bottom for.
        """
        def block(heading: str, items: list[str]) -> list[str]:
            return [heading] + (list(items) if items else ["-"])

        def optional(heading: str, items: list[str]) -> list[str]:
            return ([heading] + list(items) + [""]) if items else []

        lines = ["WE ARE HIRING!", self.judul_pekerjaan or "-", ""]
        lines += block("Benefit", self.benefit) + [""]
        lines += block("Deskripsi Pekerjaan / Tugas Utama", self.tugas) + [""]
        lines += optional("Berkas", self.berkas)
        lines += block("Lokasi / Penempatan", self.lokasi or
                       ([self.alamat] if self.alamat else [])) + [""]
        lines += optional("Informasi Tambahan", self.informasi_tambahan)
        lines += block("Contact Person", self.kontak)
        return chr(10).join(lines)

    def as_debug_dict(self) -> dict[str, Any]:
        return {
            "sumber_url": self.sumber_url,
            "perusahaan": self.perusahaan,
            "no_telepon": self.no_telepon,
            "no_telepon_cadangan": self.phone_spares,
            "email": self.email,
            "email_cadangan": self.email_spares,
            "alamat": self.alamat,
            "benefit": self.benefit,
            "tugas": self.tugas,
            "lokasi": self.lokasi,
            "kontak": self.kontak,
            "deskripsi": self.deskripsi_template(),
            "persyaratan": self.persyaratan,
            "berkas": self.berkas,
            "informasi_tambahan": self.informasi_tambahan,
            "judul_pekerjaan": self.judul_pekerjaan,
            "pic_name": self.pic_name,
            "pengalaman": self.pengalaman,
            "domisili": self.domisili,
            "deadline": self.deadline,
            "deadline_source": self.deadline_source,
            "expired": self.expired,
            "kategori": self.kategori,
            "subkategori": self.subkategori,
            "match_method": self.match_method,
            "match_score": self.match_score,
            "status": self.status,
            "review_reasons": self.review_reasons,
            "post_id": self.post_id,
            "account_username": self.account_username,
            "published_at_local": self.published_at_local,
            "dedup_key": self.dedup_key,
            "position_index": self.position_index,
            "pendidikan": self.pendidikan,
            "tipe_pekerjaan": self.tipe_pekerjaan,
            "gaji_min": self.gaji_min,
            "gaji_max": self.gaji_max,
            "extractor": self.extractor,
            "llm_notes": self.llm_notes,
        }


@dataclass
class CleanResult:
    province: Optional[str]
    source_path: str
    clean: list[CleanRecord] = dc_field(default_factory=list)
    review: list[CleanRecord] = dc_field(default_factory=list)
    debug: list[CleanRecord] = dc_field(default_factory=list)
    total_records: int = 0
    job_posts: int = 0
    duplicates_removed: int = 0
    dropped_junk: int = 0
    fallback_titles: list[str] = dc_field(default_factory=list)
    #: Job posts whose rows came from the LLM extractor.
    llm_posts: int = 0


class CleanerResources:
    """Config-driven objects built once per run and shared across records."""

    def __init__(self, keywords: dict, locations: dict, categories: dict,
                 category_keywords: dict, location_detection_cfg: dict | None = None):
        self.keywords = keywords
        self.caption_extractor = CaptionExtractor(keywords)
        self.location_detector = LocationDetector(locations, location_detection_cfg)
        self.taxonomy = TaxonomyMatcher(categories, category_keywords)
        self.occupations = {
            t.lower() for t in
            (keywords.get("signals", {}).get("occupation", {}) or {}).get("terms", [])
        }
        self._occupation_re = self._compile_occupations(self.occupations)
        self.location_names = self._squash_location_names(locations)
        # Squashed names cannot be compared against a rendered flyer line,
        # so keep a spaced-and-normalised copy for the chrome filter too.
        self.location_display_names = self._display_location_names(locations)
        # The taxonomy's 161 subcategory names and 647 synonyms are the widest
        # list of real job titles this project has. Reusing it as the title
        # gate's POSITIVE signal means a new category automatically teaches the
        # gate a new role, with no second list to maintain.
        self.title_gate = fields.TitleGate(
            occupations=self.occupations,
            taxonomy_terms=self.taxonomy.all_terms(),
            location_names=self.location_names,
            known_words=_vocabulary(),
        )

    @staticmethod
    def _display_location_names(locations: dict) -> frozenset[str]:
        """Normalised province/city names WITH their spaces intact."""
        names: set[str] = set()
        for prov in locations.get("provinces", []):
            for alias in [prov["name"], *(prov.get("aliases") or [])]:
                names.add(alpha_only(alias))
            for city in prov.get("cities", []):
                for alias in [city["name"], *(city.get("aliases") or [])]:
                    names.add(alpha_only(alias))
        return frozenset(n for n in names if n)

    @staticmethod
    def _squash_location_names(locations: dict) -> set[str]:
        """Squashed province/city names+aliases, so ``extract_company`` can
        reject a bare place name picked off a flyer's address block."""
        names: set[str] = set()
        for prov in locations.get("provinces", []):
            for alias in [prov["name"], *(prov.get("aliases") or [])]:
                names.add(_squash(alias))
            for city in prov.get("cities", []):
                for alias in [city["name"], *(city.get("aliases") or [])]:
                    names.add(_squash(alias))
        return names

    @staticmethod
    def _compile_occupations(terms: set[str]) -> re.Pattern[str]:
        if not terms:
            return re.compile(r"(?!x)x")  # matches nothing
        alt = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
        return re.compile(rf"(?<!\w)(?:{alt})(?!\w)")

    def has_occupation_hit(self, *texts: str | None) -> bool:
        for text in texts:
            if text and self._occupation_re.search(alpha_only(text)):
                return True
        return False


def _vocabulary() -> frozenset[str]:
    """Known Indonesian words, borrowed from the OCR word-splitter.

    Used only to tell a genuine long compound from OCR glue when judging a
    title; a word the splitter knows is not glue.
    """
    try:
        from ..utils.wordsplit import load_vocabulary

        return load_vocabulary()
    except Exception:  # a missing wordlist must never break the cleaner
        return frozenset()


def _is_aggregator_filler(caption: str | None) -> bool:
    if not caption:
        return False
    lowered = caption.lower()
    return sum(marker in lowered for marker in _AGGREGATOR_BOILERPLATE) >= 2


def _squash(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", alpha_only(text or ""))


def _dedup_key(perusahaan: str | None, judul: str, no_telepon: str | None) -> Optional[str]:
    """``None`` when neither company nor phone is known — too weak a key to dedup on."""
    if not perusahaan and not no_telepon:
        return None
    return f"{_squash(perusahaan)}|{_squash(judul)}|{no_telepon or ''}"


_WA_LINK = re.compile(r"^(?:https?://)?(?:www\.)?(?:wa\.me/|api\.whatsapp\.com/send/?\?phone=)", re.I)


def _contact_lines(
    phone: str | None, phone_spares: list[str],
    email: str | None, email_spares: list[str],
    contact: dict,
) -> list[str]:
    """Every way to apply, in the order a human would try them.

    Spares are included deliberately. They were already being extracted and
    stored but never rendered, so a flyer listing two WhatsApp numbers only
    ever showed one -- docs/DESKRIPSI.MD asks for both ("kalau nomor
    whatsapp nya ada 2 taruh aja 2 2 nya").
    """
    out: list[str] = []
    seen: set[str] = set()

    def add(value: str | None) -> None:
        if not value:
            return
        value = value.strip()
        # 2026-12-08 owner: a wa.me / api.whatsapp.com link is just the number again, so it
        # is written as the number and deduplicated against it. Links without a number
        # (group invites, wa.me/message/...) stay: nothing else reaches that chat.
        if _WA_LINK.search(value):
            phone = ContactExtractor.normalize_phone(re.split(r"[?&/#]", _WA_LINK.sub("", value))[0])
            if phone:
                value = "0" + phone[3:]
        phone = ContactExtractor.normalize_phone(value) if not re.search(r"[a-z@]", value, re.I) else None
        key = phone or value.lower()
        if key and key not in seen:
            seen.add(key)
            out.append(value)

    for value in [phone, *(phone_spares or [])]:
        add(value)
    wa = contact.get("whatsapp")
    for value in (wa if isinstance(wa, list) else [wa]):
        add(value)
    for value in [email, *(email_spares or [])]:
        add(value)
    for value in (contact.get("urls") or []):
        add(value)
    return out


def _placement_lines(items: list[str], llm: LLMExtraction | None) -> list[str]:
    """What goes under Lokasi / Penempatan.

    The regex path gathers this from whatever sat under the flyer's
    location heading, and ``keeps_as_placement`` has already thrown out
    what is not a place. A model that read the post does better still:
    it returns one address it can point to, so that is preferred when
    there is one.
    """
    if llm is not None and llm.address:
        return [llm.address]
    return list(items)


def _build_record(
    record: dict, title: str, position_index: int, resources: CleanerResources, today: _dt.date,
    *, position_ocr_text: str | None = None, include_caption: bool = True,
    llm: LLMExtraction | None = None, llm_position: LLMPosition | None = None,
    require_phone: bool = False,
) -> CleanRecord:
    caption = record.get("caption")
    ocr_text = record.get("image_ocr_text")
    contact = record.get("contact_information") or {}
    structured_phones = list(contact.get("phones") or []) + list(contact.get("raw_phones") or [])

    # Company/contact/domicile always come from the whole post, even for a
    # position that only exists on one carousel slide — a phone number or
    # brand name printed once (usually on slide 1) applies to every position
    # in the same post, not just the slide that happens to restate it.
    perusahaan = fields.extract_company(
        caption, ocr_text,
        structured_company_name=record.get("company_name"),
        account_username=record.get("account_username"),
        account_display_name=record.get("account_display_name"),
        mentions=record.get("mentions"),
        extractor=resources.caption_extractor,
        occupations=resources.occupations,
        location_names=resources.location_names,
    )
    no_telepon, spares = pick_phone(caption, ocr_text, *structured_phones)
    # The entry form requires a PIC name. Most flyers print only a number,
    # so this is None more often than not and the consumer substitutes.
    pic_name = extract_pic_name(caption, ocr_text)
    structured_emails = list(contact.get("emails") or [])
    email, email_spares = pick_email(caption, ocr_text, *structured_emails)

    if llm is not None:
        # The model read the whole post; its choices win where validation let
        # them through (llm.py already dropped anything absent from the text).
        if llm.company:
            perusahaan = llm.company
        if llm.pic_name:
            pic_name = llm.pic_name
        if llm.whatsapp:
            # Both readers agree the number is on the post; the regex ranks by
            # proximity to a contact cue, which is the better tie-breaker for
            # WHICH of several numbers to dial first.
            primary = no_telepon if no_telepon in llm.whatsapp else llm.whatsapp[0]
            others = [n for n in [no_telepon, *spares, *llm.whatsapp] if n and n != primary]
            no_telepon, spares = primary, list(dict.fromkeys(others))
        if llm.emails:
            primary_email = llm.emails[0]
            others = [e for e in [email, *email_spares, *llm.emails[1:]] if e and e != primary_email]
            email, email_spares = primary_email, list(dict.fromkeys(others))

    # Deskripsi/persyaratan/alamat/pengalaman, by contrast, are specific to
    # THIS position: a slide-derived position reads only its own slide's
    # text, never the shared caption or another slide's text — otherwise a
    # second position's requirements would bleed into the first position's
    # "shared" merged-OCR text and vice versa.
    block_caption = caption if include_caption else None
    block_source = ocr_text if position_ocr_text is None else position_ocr_text
    use_record_fallback = position_ocr_text is None and include_caption
    # The brand and the place names printed on the flyer artwork are not
    # content, and OCR scatters them through every section.
    chrome = frozenset({alpha_only(perusahaan)} if perusahaan else set())
    chrome |= resources.location_display_names
    blocks = extract_blocks(
        block_caption, block_source, resources.caption_extractor,
        record=record if use_record_fallback else {},
        chrome=chrome,
        company=perusahaan or "",
        title=title or "",
        vocab=resources.title_gate.known_words,
        occupations=frozenset(resources.occupations),
    )
    alamat = blocks.alamat
    pengalaman = fields.extract_experience(
        block_caption, block_source,
        record.get("requirements") if use_record_fallback else None,
    )

    city = record.get("city")
    province = record.get("province")
    if llm is not None and (llm.province or llm.city):
        # The flyer's own address line, read by the model, canonicalised
        # through the same alias index the scraper uses -- an unknown place
        # name changes nothing. A city alone counts too: an aggregator in
        # Ternate reposting "Cabang Ambon" (model: city Ambon, no province)
        # was filed under the aggregator's Maluku Utara until 2026-12-07.
        placed = resources.location_detector.detect(
            caption=f"{llm.city or ''}, {llm.province}".strip(", "),
        )
        if placed.province:
            province = placed.province
            city = placed.city or city
    if not city:
        detected = resources.location_detector.detect(
            caption=caption,
            hashtags=record.get("hashtags"),
            ocr_text=ocr_text,
            ig_location_name=record.get("ig_location_name"),
            account_province=record.get("source_account_province") or province,
        )
        city = detected.city
        province = province or detected.province
    domisili = fields.format_domisili(province, city)

    published = dates_id.publish_date(record)
    deadline_date, deadline_source = dates_id.resolve_deadline((caption, ocr_text), published)
    if llm is not None and llm.deadline and deadline_source == "publish+1m":
        # The regex found no explicit deadline; the model did (and llm.py
        # checked it is a plausible date). An explicit regex hit still wins.
        deadline_date, deadline_source = _dt.date.fromisoformat(llm.deadline), "llm"
    expired = deadline_date < today

    tugas, persyaratan, benefit = blocks.tugas, blocks.persyaratan, blocks.benefit
    pendidikan = tipe_pekerjaan = None
    gaji_min = gaji_max = None
    if llm_position is not None:
        # The prompt tells the model to return [] when the post lists no
        # duties, so an empty answer is usually correct. Falling back to the
        # heading-less salvage there is what put banners, addresses and
        # requirements under "Tugas Utama" (2026-10-02: "LOKER UPDATE DI
        # INFOLOKERLAHAT!", "DIBUTUHKAN — SALES WANITA"). A real duties
        # section the model missed is still kept.
        tugas = llm_position.duties or ([] if blocks.tugas_from_salvage else tugas)
        persyaratan = llm_position.requirements or persyaratan
        benefit = llm_position.benefits or benefit
        if llm_position.experience_years_min:
            pengalaman = f"Min. {llm_position.experience_years_min} tahun"
        elif llm_position.experience_years_min == 0:
            pengalaman = "Fresh Graduate"
        pendidikan = llm_position.education
        tipe_pekerjaan = llm_position.job_type
        gaji_min, gaji_max = llm_position.salary_min, llm_position.salary_max

    match = resources.taxonomy.match(
        title, category_hint=llm_position.category if llm_position else None,
    )

    reasons: list[str] = []
    if not domisili:
        reasons.append("domisili tidak ditemukan")
    if require_phone and not no_telepon:
        # The operator's rule: a vacancy nobody can WhatsApp is not worth
        # entering. Kept as a review reason (not a silent drop) so the count
        # of what was left out stays visible in review.txt.
        reasons.append("tidak ada nomor telepon")
    elif not perusahaan and not no_telepon:
        reasons.append("perusahaan dan no_telepon dua-duanya kosong")
    if expired:
        reasons.append(f"deadline sudah lewat ({dates_id.format_date(deadline_date)})")
    if match.method == "fallback":
        reasons.append("kategori jatuh ke Lainnya/Lainnya")
    status = "review" if reasons else "clean"

    return CleanRecord(
        sumber_url=record.get("post_url") or "",
        perusahaan=perusahaan,
        no_telepon=no_telepon,
        email=email,
        judul_pekerjaan=title,
        pic_name=pic_name,
        pengalaman=pengalaman,
        domisili=domisili,
        alamat=alamat,
        benefit=benefit,
        tugas=tugas,
        lokasi=_placement_lines(blocks.lokasi, llm),
        kontak=_contact_lines(no_telepon, spares, email, email_spares, contact),
        persyaratan=persyaratan,
        berkas=blocks.berkas,
        informasi_tambahan=blocks.informasi_tambahan,
        email_spares=email_spares,
        deadline=dates_id.format_date(deadline_date),
        kategori=match.category,
        subkategori=match.subcategory,
        post_id=record.get("post_id"),
        account_username=record.get("account_username"),
        published_at_local=record.get("published_at_local"),
        phone_spares=spares,
        match_method=match.method,
        match_score=match.score,
        deadline_source=deadline_source,
        expired=expired,
        status=status,
        review_reasons=reasons,
        dedup_key=_dedup_key(perusahaan, title, no_telepon),
        position_index=position_index,
        pendidikan=pendidikan,
        tipe_pekerjaan=tipe_pekerjaan,
        gaji_min=gaji_min,
        gaji_max=gaji_max,
        extractor=f"llm:{llm.model}" if llm is not None else "regex",
        llm_notes=list(llm.notes) if llm is not None else [],
    )


def clean_payload(payload: dict, source_path: str, resources: CleanerResources,
                   today: _dt.date | None = None, *, llm: LLMExtractor | None = None,
                   require_phone: bool = False) -> CleanResult:
    """Process one already-loaded ``data/processed/<date>/<Province>.json`` payload.

    With ``llm`` given, every job post the extractor is willing to read
    (:meth:`LLMExtractor.wants`) is read by the model first and its positions
    become the rows; the regex path below handles the rest, and any post the
    model could not answer for. ``require_phone`` sends a row with no mobile
    number to review instead of clean.
    """
    today = today or _dt.datetime.now().date()
    records = payload.get("records", [])
    result = CleanResult(province=payload.get("province"), source_path=source_path,
                          total_records=len(records))

    all_rows: list[CleanRecord] = []
    if llm is not None:
        # Several posts in flight at once; extract() below then answers from
        # memory. A slow model no longer holds every post behind it.
        llm.prefetch([r for r in records if r.get("is_job_post")])
    for record in records:
        if not record.get("is_job_post"):
            continue
        result.job_posts += 1

        extraction = llm.extract(record) if llm is not None and llm.wants(record) else None
        if extraction is not None and extraction.positions:
            result.llm_posts += 1
            for idx, position in enumerate(extraction.positions, start=1):
                row = _build_record(
                    record, position.title, idx, resources, today,
                    llm=extraction, llm_position=position, require_phone=require_phone,
                )
                all_rows.append(row)
                if row.match_method == "fallback" and row.judul_pekerjaan not in result.fallback_titles:
                    result.fallback_titles.append(row.judul_pekerjaan)
            continue

        caption = record.get("caption")
        ocr_text = record.get("image_ocr_text")
        rejected: list[str] = []
        titles = fields.extract_titles(
            caption, ocr_text, resources.caption_extractor,
            resources.title_gate, rejected,
        )

        if not titles:
            if _is_aggregator_filler(caption) and not resources.has_occupation_hit(caption, ocr_text):
                result.dropped_junk += 1
                continue
            # Incomplete but not obviously junk: still worth a human look.
            titles = [""]

        # (title, source_ocr_text | None, include_caption) — a carousel's later
        # slides are scanned on their own: slide 1 is already covered by the
        # merged-text pass above, so only slide 2+ can hold a position the
        # first pass could not see. A slide that names no distinct role is
        # simply skipped — not a new position. When there IS more than one
        # slide, the title(s) the merged-text pass found are also capped to
        # slide 1's own text (not the full merged blob) so a second slide's
        # requirements never bleed into the first position's — a single-image
        # post (the "one shared Kualifikasi block for several listed roles"
        # case) is unaffected since there slide 1's text IS the whole blob.
        slides = record.get("image_ocr_slides") or []
        primary_ocr_text = slides[0] if len(slides) > 1 else None
        positions: list[tuple[str, str | None, bool]] = [(t, primary_ocr_text, True) for t in titles]
        if len(slides) > 1:
            seen = {_squash(t) for t, _, _ in positions if t}
            for slide_text in slides[1:]:
                for slide_title in fields.extract_titles(
                    None, slide_text, resources.caption_extractor, resources.title_gate,
                ):
                    key = _squash(slide_title)
                    if key in seen:
                        continue  # same role restated on another slide, not a new position
                    seen.add(key)
                    positions.append((slide_title, slide_text, False))

        for idx, (title, slide_text, include_caption) in enumerate(positions, start=1):
            if not title:
                row = _build_record(record, "", idx, resources, today, require_phone=require_phone)
                row.judul_pekerjaan = "-"
                # Prefer the specific reason ("ajakan/CTA, bukan nama jabatan")
                # over the generic one: it tells a human reviewer whether the
                # title is missing or merely unusable, which changes what they
                # do about it.
                detail = (
                    f"judul bukan nama jabatan: {rejected[0]}"
                    if rejected else "judul_pekerjaan tidak ditemukan"
                )
                if detail not in row.review_reasons:
                    row.review_reasons.insert(0, detail)
                row.status = "review"
            else:
                row = _build_record(
                    record, title, idx, resources, today,
                    position_ocr_text=slide_text, include_caption=include_caption,
                    require_phone=require_phone,
                )
            all_rows.append(row)
            if row.match_method == "fallback" and row.judul_pekerjaan not in result.fallback_titles:
                result.fallback_titles.append(row.judul_pekerjaan)

    # Dedup: earliest published_at_local wins within a dedup key.
    all_rows.sort(key=lambda r: r.published_at_local or "")
    seen: dict[str, CleanRecord] = {}
    kept: list[CleanRecord] = []
    for row in all_rows:
        if row.dedup_key is None:
            kept.append(row)
            continue
        if row.dedup_key in seen:
            result.duplicates_removed += 1
            continue
        seen[row.dedup_key] = row
        kept.append(row)

    result.debug = kept
    result.clean = [r for r in kept if r.status == "clean"]
    result.review = [r for r in kept if r.status == "review"]
    return result
