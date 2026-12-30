#!/usr/bin/env python3
"""Generator for config/locations.json -- PHASE 1 geographic master dataset,
all 38 Indonesian provinces.

WHY A GENERATOR INSTEAD OF HAND-WRITING ~514 JSON ENTRIES
-----------------------------------------------------------
Typing 514 regency/city objects by hand risks silent copy-paste errors (wrong
type, duplicated code, mismatched province). This script keeps the source
data as plain Python tuples -- easy to diff, easy to spot-check counts against
official totals -- and derives the repetitive parts (codes, base aliases).

DATA PROVENANCE
----------------
- Province set (38) and 2-digit Kemendagri codes: standard, unchanged for
  years (this project's own knowledge; Papua-region codes 91-96 reflect the
  2022 pemekaran).
- Regency/city lists for Sumatra/Java/Kalimantan/Sulawesi/Bali/Nusa
  Tenggara/Maluku: standard administrative structure, stable for a decade+.
- Papua-region structure (post-2022 split into 6 provinces) was cross-checked
  against a live web search 2026-08-11 (id.wikipedia.org "Daftar kabupaten
  dan kota di Papua*", indonesia.go.id) specifically because it is the newest
  and least-memorized part of the hierarchy. Matches: Papua 8 kab + 1 kota,
  Papua Tengah 8 kab, Papua Pegunungan 8 kab, Papua Selatan 4 kab, Papua
  Barat 7 kab, Papua Barat Daya 5 kab + 1 kota = 42 total, matching the
  commonly-cited "42 kabupaten/kota pasca-pemekaran Papua" figure.
- Total sanity check: this script's data sums to exactly 514 regencies/cities
  (416 kabupaten + 98 kota), which is Indonesia's well-known official count
  -- a strong (not absolute) internal-consistency signal.

REGENCY-LEVEL CODES ARE NOT A VERIFIED BPS LOOKUP.
Codes are generated deterministically as {province_code}.{seq} where seq is
01, 02, ... for kabupaten (alphabetical) and 71, 72, ... for kota
(alphabetical) -- the standard BPS *convention* (kabupaten low numbers, kota
71+), but NOT necessarily each specific regency's real assigned number (BPS
assigns those by historical establishment order, not alphabetically). This is
safe here because `code` is reference metadata only -- grep confirms nothing
in src/ matches candidates or scores by code, only by `name`/`aliases`
(see src/candidates.py, src/scoring.py). If you need codes that match BPS
exactly (e.g. to join against an external BPS dataset), re-derive them from
BPS's own kode-wilayah publication instead of trusting this file's codes.

ALIASES ARE FOR SEARCH-EXPANSION ONLY (project-wide rule, see _comment in the
output and .ai project rules) -- never treated as proof an account is
relevant. Kept deliberately conservative for the 37 new provinces: official
name + "Kabupaten X"/"Kota X" prefixed form (always accurate, never
fabricated) + well-established provincial abbreviations (Jabar, Sumut, NTB,
...). Did NOT invent per-regency nicknames for all 514 entries the way
Lampung's hand-curated aliases do (Lamsel, Lambar, ...) -- that requires
real local-usage knowledge per regency, which isn't safely generalizable.
Add real ones as they're confirmed, the same way Lampung's were.

Lampung's existing hand-crafted block (province code 18) is preserved
untouched by this script -- it is not regenerated, only carried over.

Usage:
    venv/bin/python3 tools/build_locations.py            # print + validate only
    venv/bin/python3 tools/build_locations.py --write     # write config/locations.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCATIONS_PATH = ROOT / "config" / "locations.json"

# (province_name, province_code, province_aliases, kabupaten_names, kota_names)
# Names are official BPS/Kemendagri short forms (no "Kabupaten"/"Kota" prefix
# -- the schema's own `type` field carries that distinction, same convention
# as the existing Lampung block).
PROVINCES: list[tuple[str, str, list[str], list[str], list[str]]] = [
    ("Aceh", "11", ["Aceh", "Nanggroe Aceh Darussalam", "NAD", "Provinsi Aceh"],
     ["Aceh Barat", "Aceh Barat Daya", "Aceh Besar", "Aceh Jaya", "Aceh Selatan",
      "Aceh Singkil", "Aceh Tamiang", "Aceh Tengah", "Aceh Tenggara", "Aceh Timur",
      "Aceh Utara", "Bener Meriah", "Bireuen", "Gayo Lues", "Nagan Raya", "Pidie",
      "Pidie Jaya", "Simeulue"],
     ["Banda Aceh", "Langsa", "Lhokseumawe", "Sabang", "Subulussalam"]),

    ("Sumatera Utara", "12", ["Sumatera Utara", "Sumut", "Provinsi Sumatera Utara"],
     ["Asahan", "Batu Bara", "Dairi", "Deli Serdang", "Humbang Hasundutan", "Karo",
      "Labuhanbatu", "Labuhanbatu Selatan", "Labuhanbatu Utara", "Langkat",
      "Mandailing Natal", "Nias", "Nias Barat", "Nias Selatan", "Nias Utara",
      "Padang Lawas", "Padang Lawas Utara", "Pakpak Bharat", "Samosir",
      "Serdang Bedagai", "Simalungun", "Tapanuli Selatan", "Tapanuli Tengah",
      "Tapanuli Utara", "Toba"],
     ["Binjai", "Gunungsitoli", "Medan", "Padang Sidempuan", "Pematangsiantar",
      "Sibolga", "Tanjungbalai", "Tebing Tinggi"]),

    ("Sumatera Barat", "13", ["Sumatera Barat", "Sumbar"],
     ["Agam", "Dharmasraya", "Kepulauan Mentawai", "Lima Puluh Kota",
      "Padang Pariaman", "Pasaman", "Pasaman Barat", "Pesisir Selatan",
      "Sijunjung", "Solok", "Solok Selatan", "Tanah Datar"],
     ["Bukittinggi", "Padang", "Padang Panjang", "Pariaman", "Payakumbuh",
      "Sawahlunto", "Solok"]),

    ("Riau", "14", ["Riau"],
     ["Bengkalis", "Indragiri Hilir", "Indragiri Hulu", "Kampar",
      "Kepulauan Meranti", "Kuantan Singingi", "Pelalawan", "Rokan Hilir",
      "Rokan Hulu", "Siak"],
     ["Dumai", "Pekanbaru"]),

    ("Jambi", "15", ["Jambi"],
     ["Batanghari", "Bungo", "Kerinci", "Merangin", "Muaro Jambi", "Sarolangun",
      "Tanjung Jabung Barat", "Tanjung Jabung Timur", "Tebo"],
     ["Jambi", "Sungai Penuh"]),

    ("Sumatera Selatan", "16", ["Sumatera Selatan", "Sumsel"],
     ["Banyuasin", "Empat Lawang", "Lahat", "Muara Enim", "Musi Banyuasin",
      "Musi Rawas", "Musi Rawas Utara", "Ogan Ilir", "Ogan Komering Ilir",
      "Ogan Komering Ulu", "Ogan Komering Ulu Selatan", "Ogan Komering Ulu Timur",
      "Penukal Abab Lematang Ilir"],
     ["Lubuklinggau", "Pagar Alam", "Palembang", "Prabumulih"]),

    ("Bengkulu", "17", ["Bengkulu"],
     ["Bengkulu Selatan", "Bengkulu Tengah", "Bengkulu Utara", "Kaur", "Kepahiang",
      "Lebong", "Mukomuko", "Rejang Lebong", "Seluma"],
     ["Bengkulu"]),

    # Lampung (code 18) intentionally NOT here -- preserved from the existing
    # hand-curated block, see merge logic in main().

    ("Kepulauan Bangka Belitung", "19", ["Kepulauan Bangka Belitung", "Bangka Belitung", "Babel"],
     ["Bangka", "Bangka Barat", "Bangka Selatan", "Bangka Tengah", "Belitung",
      "Belitung Timur"],
     ["Pangkalpinang"]),

    ("Kepulauan Riau", "21", ["Kepulauan Riau", "Kepri"],
     ["Bintan", "Karimun", "Kepulauan Anambas", "Lingga", "Natuna"],
     ["Batam", "Tanjungpinang"]),

    ("DKI Jakarta", "31", ["DKI Jakarta", "Jakarta", "Daerah Khusus Ibukota Jakarta", "Jakarta Raya"],
     ["Kepulauan Seribu"],
     ["Jakarta Barat", "Jakarta Pusat", "Jakarta Selatan", "Jakarta Timur", "Jakarta Utara"]),

    ("Jawa Barat", "32", ["Jawa Barat", "Jabar"],
     ["Bandung", "Bandung Barat", "Bekasi", "Bogor", "Ciamis", "Cianjur", "Cirebon",
      "Garut", "Indramayu", "Karawang", "Kuningan", "Majalengka", "Pangandaran",
      "Purwakarta", "Subang", "Sukabumi", "Sumedang", "Tasikmalaya"],
     ["Bandung", "Banjar", "Bekasi", "Bogor", "Cimahi", "Cirebon", "Depok",
      "Sukabumi", "Tasikmalaya"]),

    ("Jawa Tengah", "33", ["Jawa Tengah", "Jateng"],
     ["Banjarnegara", "Banyumas", "Batang", "Blora", "Boyolali", "Brebes",
      "Cilacap", "Demak", "Grobogan", "Jepara", "Karanganyar", "Kebumen",
      "Kendal", "Klaten", "Kudus", "Magelang", "Pati", "Pekalongan", "Pemalang",
      "Purbalingga", "Purworejo", "Rembang", "Semarang", "Sragen", "Sukoharjo",
      "Tegal", "Temanggung", "Wonogiri", "Wonosobo"],
     ["Magelang", "Pekalongan", "Salatiga", "Semarang", "Surakarta", "Tegal"]),

    ("DI Yogyakarta", "34",
     ["DI Yogyakarta", "Daerah Istimewa Yogyakarta", "DIY", "Yogyakarta", "Jogja", "Jogjakarta"],
     ["Bantul", "Gunungkidul", "Kulon Progo", "Sleman"],
     ["Yogyakarta"]),

    ("Jawa Timur", "35", ["Jawa Timur", "Jatim"],
     ["Bangkalan", "Banyuwangi", "Blitar", "Bojonegoro", "Bondowoso", "Gresik",
      "Jember", "Jombang", "Kediri", "Lamongan", "Lumajang", "Madiun", "Magetan",
      "Malang", "Mojokerto", "Nganjuk", "Ngawi", "Pacitan", "Pamekasan",
      "Pasuruan", "Ponorogo", "Probolinggo", "Sampang", "Sidoarjo", "Situbondo",
      "Sumenep", "Trenggalek", "Tuban", "Tulungagung"],
     ["Batu", "Blitar", "Kediri", "Madiun", "Malang", "Mojokerto", "Pasuruan",
      "Probolinggo", "Surabaya"]),

    ("Banten", "36", ["Banten"],
     ["Lebak", "Pandeglang", "Serang", "Tangerang"],
     ["Cilegon", "Serang", "Tangerang", "Tangerang Selatan"]),

    ("Bali", "51", ["Bali"],
     ["Badung", "Bangli", "Buleleng", "Gianyar", "Jembrana", "Karangasem",
      "Klungkung", "Tabanan"],
     ["Denpasar"]),

    ("Nusa Tenggara Barat", "52", ["Nusa Tenggara Barat", "NTB"],
     ["Bima", "Dompu", "Lombok Barat", "Lombok Tengah", "Lombok Timur",
      "Lombok Utara", "Sumbawa", "Sumbawa Barat"],
     ["Bima", "Mataram"]),

    ("Nusa Tenggara Timur", "53", ["Nusa Tenggara Timur", "NTT"],
     ["Alor", "Belu", "Ende", "Flores Timur", "Kupang", "Lembata", "Malaka",
      "Manggarai", "Manggarai Barat", "Manggarai Timur", "Nagekeo", "Ngada",
      "Rote Ndao", "Sabu Raijua", "Sikka", "Sumba Barat", "Sumba Barat Daya",
      "Sumba Tengah", "Sumba Timur", "Timor Tengah Selatan", "Timor Tengah Utara"],
     ["Kupang"]),

    ("Kalimantan Barat", "61", ["Kalimantan Barat", "Kalbar"],
     ["Bengkayang", "Kapuas Hulu", "Kayong Utara", "Ketapang", "Kubu Raya",
      "Landak", "Melawi", "Mempawah", "Sambas", "Sanggau", "Sekadau", "Sintang"],
     ["Pontianak", "Singkawang"]),

    ("Kalimantan Tengah", "62", ["Kalimantan Tengah", "Kalteng"],
     ["Barito Selatan", "Barito Timur", "Barito Utara", "Gunung Mas", "Kapuas",
      "Katingan", "Kotawaringin Barat", "Kotawaringin Timur", "Lamandau",
      "Murung Raya", "Pulang Pisau", "Seruyan", "Sukamara"],
     ["Palangka Raya"]),

    ("Kalimantan Selatan", "63", ["Kalimantan Selatan", "Kalsel"],
     ["Balangan", "Banjar", "Barito Kuala", "Hulu Sungai Selatan",
      "Hulu Sungai Tengah", "Hulu Sungai Utara", "Kotabaru", "Tabalong",
      "Tanah Bumbu", "Tanah Laut", "Tapin"],
     ["Banjarbaru", "Banjarmasin"]),

    ("Kalimantan Timur", "64", ["Kalimantan Timur", "Kaltim"],
     ["Berau", "Kutai Barat", "Kutai Kartanegara", "Kutai Timur", "Mahakam Ulu",
      "Paser", "Penajam Paser Utara"],
     ["Balikpapan", "Bontang", "Samarinda"]),

    ("Kalimantan Utara", "65", ["Kalimantan Utara", "Kaltara"],
     ["Bulungan", "Malinau", "Nunukan", "Tana Tidung"],
     ["Tarakan"]),

    ("Sulawesi Utara", "71", ["Sulawesi Utara", "Sulut"],
     ["Bolaang Mongondow", "Bolaang Mongondow Selatan", "Bolaang Mongondow Timur",
      "Bolaang Mongondow Utara", "Kepulauan Sangihe", "Kepulauan Siau Tagulandang Biaro",
      "Kepulauan Talaud", "Minahasa", "Minahasa Selatan", "Minahasa Tenggara",
      "Minahasa Utara"],
     ["Bitung", "Kotamobagu", "Manado", "Tomohon"]),

    ("Sulawesi Tengah", "72", ["Sulawesi Tengah", "Sulteng"],
     ["Banggai", "Banggai Kepulauan", "Banggai Laut", "Buol", "Donggala",
      "Morowali", "Morowali Utara", "Parigi Moutong", "Poso", "Sigi",
      "Tojo Una-Una", "Toli-Toli"],
     ["Palu"]),

    ("Sulawesi Selatan", "73", ["Sulawesi Selatan", "Sulsel"],
     ["Bantaeng", "Barru", "Bone", "Bulukumba", "Enrekang", "Gowa", "Jeneponto",
      "Kepulauan Selayar", "Luwu", "Luwu Timur", "Luwu Utara", "Maros",
      "Pangkajene dan Kepulauan", "Pinrang", "Sidenreng Rappang", "Sinjai",
      "Soppeng", "Takalar", "Tana Toraja", "Toraja Utara", "Wajo"],
     ["Makassar", "Palopo", "Parepare"]),

    ("Sulawesi Tenggara", "74", ["Sulawesi Tenggara", "Sultra"],
     ["Bombana", "Buton", "Buton Selatan", "Buton Tengah", "Buton Utara",
      "Kolaka", "Kolaka Timur", "Kolaka Utara", "Konawe", "Konawe Kepulauan",
      "Konawe Selatan", "Konawe Utara", "Muna", "Muna Barat", "Wakatobi"],
     ["Baubau", "Kendari"]),

    ("Gorontalo", "75", ["Gorontalo"],
     ["Boalemo", "Bone Bolango", "Gorontalo", "Gorontalo Utara", "Pohuwato"],
     ["Gorontalo"]),

    ("Sulawesi Barat", "76", ["Sulawesi Barat", "Sulbar"],
     ["Majene", "Mamasa", "Mamuju", "Mamuju Tengah", "Pasangkayu", "Polewali Mandar"],
     []),

    ("Maluku", "81", ["Maluku"],
     ["Buru", "Buru Selatan", "Kepulauan Aru", "Kepulauan Tanimbar",
      "Maluku Barat Daya", "Maluku Tengah", "Maluku Tenggara",
      "Seram Bagian Barat", "Seram Bagian Timur"],
     ["Ambon", "Tual"]),

    ("Maluku Utara", "82", ["Maluku Utara", "Malut"],
     ["Halmahera Barat", "Halmahera Selatan", "Halmahera Tengah", "Halmahera Timur",
      "Halmahera Utara", "Kepulauan Sula", "Pulau Morotai", "Pulau Taliabu"],
     ["Ternate", "Tidore Kepulauan"]),

    # Papua region -- post-2022 pemekaran, structure cross-checked live 2026-08-11
    # (see module docstring). 42 kabupaten/kota total across these 6 provinces.
    ("Papua", "91", ["Papua"],
     ["Biak Numfor", "Jayapura", "Keerom", "Kepulauan Yapen", "Mamberamo Raya",
      "Sarmi", "Supiori", "Waropen"],
     ["Jayapura"]),

    ("Papua Barat", "92", ["Papua Barat"],
     ["Fakfak", "Kaimana", "Manokwari", "Manokwari Selatan", "Pegunungan Arfak",
      "Teluk Bintuni", "Teluk Wondama"],
     []),

    ("Papua Selatan", "93", ["Papua Selatan"],
     ["Asmat", "Boven Digoel", "Mappi", "Merauke"],
     []),

    ("Papua Tengah", "94", ["Papua Tengah"],
     ["Deiyai", "Dogiyai", "Intan Jaya", "Mimika", "Nabire", "Paniai", "Puncak",
      "Puncak Jaya"],
     []),

    ("Papua Pegunungan", "95", ["Papua Pegunungan"],
     ["Jayawijaya", "Lanny Jaya", "Mamberamo Tengah", "Nduga", "Pegunungan Bintang",
      "Tolikara", "Yahukimo", "Yalimo"],
     []),

    ("Papua Barat Daya", "96", ["Papua Barat Daya"],
     ["Maybrat", "Raja Ampat", "Sorong", "Sorong Selatan", "Tambrauw"],
     ["Sorong"]),
]

# Well-known, safe local aliases layered on top of the baseline generation --
# real established short names, not invented per-regency. Deliberately small;
# grows over time the same way Lampung's did.
EXTRA_ALIASES: dict[str, list[str]] = {
    "Jakarta Selatan": ["Jaksel"],
    "Jakarta Utara": ["Jakut"],
    "Jakarta Barat": ["Jakbar"],
    "Jakarta Timur": ["Jaktim"],
    "Jakarta Pusat": ["Jakpus"],
    "Bandar Lampung": ["BDL"],  # kept for cross-reference; Lampung block itself is untouched
}


def build_regencies(province_code: str, kabupaten: list[str], kota: list[str]) -> list[dict]:
    out = []
    for i, name in enumerate(sorted(kabupaten), start=1):
        aliases = [name, f"Kabupaten {name}", f"Kab. {name}"] + EXTRA_ALIASES.get(name, [])
        out.append({
            "name": name,
            "code": f"{province_code}.{i:02d}",
            "type": "kabupaten",
            "aliases": list(dict.fromkeys(aliases)),
        })
    for i, name in enumerate(sorted(kota), start=71):
        aliases = [name, f"Kota {name}"] + EXTRA_ALIASES.get(name, [])
        out.append({
            "name": name,
            "code": f"{province_code}.{i:02d}",
            "type": "kota",
            "aliases": list(dict.fromkeys(aliases)),
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write", action="store_true", help="write config/locations.json (default: validate + print summary only)")
    args = ap.parse_args()

    existing = json.loads(LOCATIONS_PATH.read_text(encoding="utf-8"))
    lampung_block = next(p for p in existing["provinces"] if p["name"] == "Lampung")

    provinces = [lampung_block]
    total_kab = total_kota = 0
    seen_names = {"Lampung"}
    for name, code, aliases, kab, kota in PROVINCES:
        if name in seen_names:
            raise AssertionError(f"duplicate province: {name}")
        seen_names.add(name)
        regencies = build_regencies(code, kab, kota)
        total_kab += len(kab)
        total_kota += len(kota)
        provinces.append({
            "name": name,
            "code": code,
            "aliases": aliases,
            "regencies": regencies,
        })

    # Keep a stable, readable order: Lampung first (historical), then the
    # rest as authored (already grouped by region).
    result = {
        "_comment": existing["_comment"] + (
            " -- Extended 2026-08-11 to all 38 provinces via "
            "tools/build_locations.py (deterministic generator, see its "
            "docstring for data provenance and code-generation caveats)."
        ),
        "provinces": provinces,
    }

    total_regencies = sum(len(p["regencies"]) for p in provinces)
    print(f"provinces total     : {len(provinces)} (expect 38)")
    print(f"regencies/cities    : {total_regencies} (expect 514 = 416 kabupaten + 98 kota)")
    print(f"  kabupaten (new 37): {total_kab}")
    print(f"  kota (new 37)     : {total_kota}")
    print(f"  Lampung block     : {len(lampung_block['regencies'])} (preserved, not regenerated)")

    assert len(provinces) == 38, f"expected 38 provinces, got {len(provinces)}"
    assert total_regencies == 514, f"expected 514 regencies/cities total, got {total_regencies}"
    codes = [p["code"] for p in provinces]
    assert len(set(codes)) == len(codes), "duplicate province code"
    for p in provinces:
        rc = [r["code"] for r in p["regencies"]]
        assert len(set(rc)) == len(rc), f"duplicate regency code in {p['name']}"
        # Same name + different type is a REAL, common case in Indonesia
        # (Kabupaten Bandung vs Kota Bandung, Kabupaten Solok vs Kota Solok,
        # Kabupaten Bogor vs Kota Bogor, ...) -- only (name, type) must be
        # unique, not name alone.
        name_type_pairs = [(r["name"], r["type"]) for r in p["regencies"]]
        assert len(set(name_type_pairs)) == len(name_type_pairs), f"duplicate (name, type) in {p['name']}"

    if args.write:
        LOCATIONS_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nwrote {LOCATIONS_PATH}")
    else:
        print("\nDRY RUN -- pass --write to save to config/locations.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
