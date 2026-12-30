"""The title gate: reject flyer chrome, keep real roles.

Two directions on purpose. A filter that only proves it rejects junk can pass
while quietly discarding half the genuine vacancies — which is the failure mode
that matters here, because over half the real titles in this dataset are absent
from the taxonomy ("Penjaga Kost Putri", "Tenaga Cuci Mobil"). So every reject
case below is paired with an accept case that must survive it.
"""

from __future__ import annotations

import pytest

from src.cleaning.fields import TitleGate
from src.cleaning.title_filter import has_occupation_signal, rejection_reason


@pytest.fixture(scope="module")
def categories(project_root) -> dict:
    import json
    return json.loads((project_root / "config" / "categories.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def category_keywords(project_root) -> dict:
    import json
    return json.loads(
        (project_root / "config" / "category_keywords.json").read_text(encoding="utf-8")
    )


@pytest.fixture(scope="module")
def gate(keywords, locations, categories, category_keywords):
    from src.cleaning.taxonomy import TaxonomyMatcher
    from src.utils.wordsplit import load_vocabulary

    occupations = {
        t.lower() for t in
        (keywords.get("signals", {}).get("occupation", {}) or {}).get("terms", [])
    }
    names = set()
    for prov in locations.get("provinces", []):
        names.add(prov["name"].lower())
        for city in prov.get("cities", []):
            names.add(city["name"].lower())
    return TitleGate(
        occupations=occupations,
        taxonomy_terms=TaxonomyMatcher(categories, category_keywords).all_terms(),
        location_names=names,
        known_words=load_vocabulary(),
    )


class TestRejectsChrome:
    @pytest.mark.parametrize("junk", [
        "Applynow",                             # CTA, seen verbatim in output
        "Join Our Team",
        "Yuk Bergabung Bersama Kami",
        "Upah",                                 # a pay heading, not a role
        "Benefit",
        "Kualifikasi",
        "Jointhealumbradine&loungeteam",        # OCR glue
        "Officialteamwcc",
        "Yang Asli Tidak Pernah Memungut Biaya Dalam Proses Rekrut",
        "S1 Staff & D3/D4",                     # an education requirement
        "Pria",                                 # an applicant attribute
        "Khusus Perempuan",
        "Yang Dicari",                          # a bare connector phrase
        "#lokerbandung",                        # aggregator chrome
    ])
    def test_rejected(self, gate, junk):
        assert gate.verdict(junk) is not None, f"{junk!r} should not be a job title"


class TestKeepsRealRoles:
    @pytest.mark.parametrize("title", [
        "Kasir",
        "Cook Helper",                          # the MIE KOMAK end-to-end case
        "Kasir Angkringan",
        "Social Media Specialist",
        "Teller Bank Bumn",
        "Account Executive",                    # valid, and now in the taxonomy
        "Pool Attendant (Laki-laki)",
        "Cleaning Service (Perempuan/Laki-laki)",
        "Waiter/Waitress",
        "Creative Content Specialist",
        "Marketing Perumahan",
    ])
    def test_accepted(self, gate, title):
        assert gate.verdict(title) is None, f"{title!r} is a real job title"

    @pytest.mark.parametrize("title", [
        "Penjaga Kost Putri",                   # genuine, outside the taxonomy
        "Tenaga Cuci Mobil",
        "Jaga Konter Shif Malam",
        "Penjual Sarapan Pagi",
    ])
    def test_unfamiliar_but_plausible_roles_survive(self, gate, title):
        """No occupation signal, but nothing wrong with them either.

        These are why the gate defaults to accepting an unrecognised candidate
        rather than rejecting it: the taxonomy will never cover every job.
        """
        assert gate.verdict(title) is None


class TestStrictMode:
    def test_strict_requires_a_recognised_role(self, gate):
        """The line-scanning passes use strict mode, so that landing on a
        plausible-but-unrecognised line falls through to the extractor that
        reads the whole text instead of guessing by position."""
        # "Tenaga Cuci Mobil" is a real job with no term in the taxonomy, so
        # strict mode defers rather than accepting it off a banner-adjacent line.
        assert gate.verdict("Tenaga Cuci Mobil", strict=True) is not None
        assert gate.verdict("Kasir", strict=True) is None
        # ...while the non-strict path still keeps it.
        assert gate.verdict("Tenaga Cuci Mobil") is None


class TestPrimitives:
    def test_occupation_signal_is_word_bounded(self):
        """"sales" must not fire on "ales" or inside a longer word."""
        assert has_occupation_signal("Sales Promoter", {"sales"}, [])
        assert not has_occupation_signal("Wholesales", {"sales"}, [])

    def test_rejection_reason_is_none_for_a_plain_role(self):
        assert rejection_reason("Barista Kopi") is None

    def test_digits_only_is_rejected(self):
        assert rejection_reason("000") is not None
