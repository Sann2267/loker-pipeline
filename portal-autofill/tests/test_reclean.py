"""Re-clean pass: reading the site's markup back, validating the model, rebuilding it."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import reclean  # noqa: E402

LIST_ROW = '''<table><tr><th>No</th><th>LOWONGAN</th><th>PIC</th><th>Status</th><th>Aksi</th></tr>
<tr><td>1</td><td style="min-width:200px;"><div style="font-weight:700;">Account Receivable</div>
<div style="font-size:.78rem;">Kobus Smart</div><div style="font-size:.75rem;">Manokwari</div>
<div><span>07 Sep 2026</span> <a href="https://www.instagram.com/p/Dc2vD2eTccG/?igsh=x" target="_blank">Sumber</a></div></td>
<td><div>HRD</div><div>recruitment2@contoh.id</div></td>
<td><span style="background:#d9770618;color:#d97706;">Menunggu Review</span>
<button onclick="openEvModal(9799, &quot;Account Receivable&quot;, &quot;b3ef87c8-c856-4d9f-985c-cb0e269e15f3&quot;)">Add Evidence</button></td>
<td><a href="https://portal.example/marketer/job-edit?uuid=b3ef87c8-c856-4d9f-985c-cb0e269e15f3">Edit</a></td></tr>
<tr><td>2</td><td><div>Kasir</div><div>Toko A</div><div>Jambi</div><div><span>26 Agu 2026</span>
<a href="https://www.instagram.com/p/AAA/">Sumber</a></div></td><td><div>HRD</div></td>
<td><span style="background:#16a34a18;">Dipublikasikan</span></td>
<td><a href="https://portal.example/marketer/job-edit?uuid=0692479d-0616-4ae1-af6e-dd1f6239ede2">Edit</a></td></tr></table>
<a href="?page=2">2</a><a href="?page=19">19</a>'''

EDIT_PAGE = '''<form method="POST"><input type="hidden" name="csrf_token" value="abc">
<input type="text" name="company_name" value="Kobus Smart"><input type="text" name="title" value="Account Receivable">
<select name="job_type"><option value="">-</option><option value="Penuh Waktu" selected>Penuh Waktu</option></select>
<select name="category_id" id="category_id"><option value="1">A</option><option value="22" selected >B</option></select>
<input type="date" name="deadline" value="2026-10-04">
<textarea name="description" id="description">&lt;b&gt;WE ARE HIRING!&lt;/b&gt;&lt;ul&gt;&lt;li&gt;Account Receivable&lt;/li&gt;&lt;/ul&gt;&lt;br&gt;Benefit&lt;ul&gt;&lt;li&gt;Gaji pokok UMP&lt;/li&gt;&lt;li&gt;SCAN&lt;/li&gt;&lt;/ul&gt;&lt;br&gt;Deskripsi Pekerjaan / Tugas Utama&lt;ul&gt;&lt;li&gt;Melakukan fungsikontrol dan&lt;/li&gt;&lt;li&gt;kunjungan kepada konsumen&lt;/li&gt;&lt;/ul&gt;&lt;br&gt;Contact Person&lt;ul&gt;&lt;li&gt;085618127950&lt;/li&gt;&lt;li&gt;recruitment2@contoh.id&lt;/li&gt;&lt;/ul&gt;</textarea>
<textarea name="requirements" id="requirements">&lt;ul&gt;&lt;li&gt;1. Min. Pendidikan SMA sederajat&lt;/li&gt;&lt;li&gt;Lamar Sekarang&lt;/li&gt;&lt;/ul&gt;</textarea>
<input type="url" name="source_url" value="https://www.instagram.com/p/Dc2vD2eTccG/">
<input type="file" name="evidences[]"></form>'''


def test_list_rows_carry_status_date_uuid_and_source():
    rows = reclean.parse_rows_full(LIST_ROW)
    assert len(rows) == 2
    first = rows[0]
    assert first["id"] == 9799 and first["uuid"] == "b3ef87c8-c856-4d9f-985c-cb0e269e15f3"
    assert first["title"] == "Account Receivable" and first["company"] == "Kobus Smart"
    assert first["date"] == "2026-09-07" and first["status"] == "Menunggu Review"
    assert first["source_url"].startswith("https://www.instagram.com/p/Dc2vD2eTccG/")
    assert rows[1]["date"] == "2026-08-26" and rows[1]["status"] == "Dipublikasikan"
    assert reclean._last_page(LIST_ROW) == 19


def test_edit_form_reads_selected_options_and_textareas():
    form = reclean.parse_edit_form(EDIT_PAGE)
    assert form["job_type"] == "Penuh Waktu" and form["category_id"] == "22"
    assert form["deadline"] == "2026-10-04" and "evidences[]" not in form
    assert form["description"].startswith("<b>WE ARE HIRING!</b>")
    title, sections = reclean.parse_description(form["description"])
    assert title == "Account Receivable"
    assert sections["Benefit"] == ["Gaji pokok UMP", "SCAN"]
    assert sections["Deskripsi Pekerjaan / Tugas Utama"] == ["Melakukan fungsikontrol dan", "kunjungan kepada konsumen"]
    assert sections["Contact Person"] == ["085618127950", "recruitment2@contoh.id"]
    assert reclean.parse_requirements(form["requirements"]) == ["1. Min. Pendidikan SMA sederajat", "Lamar Sekarang"]


def test_validation_keeps_grounded_items_and_drops_the_rest():
    form = reclean.parse_edit_form(EDIT_PAGE)
    _, sections = reclean.parse_description(form["description"])
    requirements = reclean.parse_requirements(form["requirements"])
    post = {"caption": "Kobus Smart membuka lowongan Account Receivable. Melakukan fungsi kontrol dan kunjungan "
                       "kepada konsumen dalam proses pembayaran kredit. Gaji pokok UMP, BPJS.",
            "ocr": "KUALIFIKASI Min. Pendidikan SMA sederajat Memiliki SIM C"}
    raw = {
        "benefit": ["Gaji pokok UMP", "BPJS", "Mobil dinas"],
        "tugas": ["1. Melakukan fungsi kontrol dan kunjungan kepada konsumen dalam proses pembayaran kredit"],
        "berkas": [], "lokasi": [], "informasi_tambahan": ["Hubungi 085618127950"],
        "persyaratan": ["Min. pendidikan SMA sederajat", "Memiliki SIM C", "Lulusan S2 Hukum"],
    }
    cleaned, notes = reclean.validate(raw, sections, requirements, post)
    assert cleaned["benefit"] == ["Gaji pokok UMP", "BPJS"]           # "Mobil dinas" is nowhere in the source
    assert cleaned["tugas"] == ["Melakukan fungsi kontrol dan kunjungan kepada konsumen dalam proses pembayaran kredit"]
    assert cleaned["informasi_tambahan"] == []                          # contact lines never go into the body
    assert cleaned["persyaratan"] == ["Min. pendidikan SMA sederajat", "Memiliki SIM C"]
    assert any("Mobil dinas" in n for n in notes) and any("Lulusan S2" in n for n in notes)


def test_empty_requirements_from_the_model_keep_the_old_ones():
    cleaned, notes = reclean.validate({"persyaratan": []}, {h: [] for h in reclean.SECTIONS}, ["Jujur"], None)
    assert cleaned["persyaratan"] == ["Jujur"] and any("dipertahankan" in n for n in notes)


def test_description_is_rebuilt_in_the_editor_shape_with_contact_verbatim():
    sections = {h: [] for h in reclean.SECTIONS}
    sections["Benefit"] = ["Gaji pokok UMP"]
    sections["Contact Person"] = ["085618127950", "recruitment2@contoh.id"]
    out = reclean.build_description("Account Receivable", sections)
    assert out == ("<b>WE ARE HIRING!</b><ul><li>Account Receivable</li></ul><br>Benefit<ul><li>Gaji pokok UMP</li></ul>"
                   "<br>Contact Person<ul><li>085618127950</li><li>recruitment2@contoh.id</li></ul>")
    # Round trip: what was built reads back the same.
    title, back = reclean.parse_description(out)
    assert title == "Account Receivable" and back["Benefit"] == ["Gaji pokok UMP"]
    assert back["Contact Person"] == ["085618127950", "recruitment2@contoh.id"]


def test_user_prompt_mentions_title_sections_and_source():
    text = reclean.user_prompt("Kasir", "Toko A", {h: [] for h in reclean.SECTIONS}, ["Jujur"],
                               {"caption": "cap", "ocr": "ocr text"})
    assert "TITLE: Kasir" in text and "- Jujur" in text and "ORIGINAL POST (caption):\ncap" in text


def test_expanded_abbreviations_and_wrong_acronyms():
    sections = {h: [] for h in reclean.SECTIONS}
    requirements = ["USIA MIN 19 thn, max 28", "Berpengalaman mengajar di sekolah/LPK", "Ga lola, bisa komputer"]
    raw = {"persyaratan": ["Usia minimal 19 tahun maksimal 28 tahun",          # expansion of min/thn/max: allowed
                           "Berpengalaman mengajar di sekolah/LKP",            # acronym changed: original text used instead
                           "Tidak dipungut biaya sepeser pun untuk melamar"]}  # invented: dropped
    cleaned, notes = reclean.validate(raw, sections, requirements, None)
    assert cleaned["persyaratan"] == ["Usia minimal 19 tahun maksimal 28 tahun",
                                      "Berpengalaman mengajar di sekolah/LPK"]
    assert any("LKP" in n and "pakai teks lama" in n for n in notes)
    assert any("dipungut" in n and "dibuang" in n for n in notes)


def test_numbering_is_stripped_from_kept_originals():
    sections = {h: [] for h in reclean.SECTIONS}
    cleaned, _ = reclean.validate({"persyaratan": []}, sections, ["1. Wanita Muslimah", "2) Usia min 18 tahun"], None)
    assert cleaned["persyaratan"] == ["Wanita Muslimah", "Usia min 18 tahun"]



class FakeRef:
    """Just enough of src.reference.Reference for resolve_meta."""

    def __init__(self):
        self.subcategories = {"14": {"kasir": "113", "sales promoter": "114", "staf toko": "117"},
                              "22": {"lainnya": "170"}}
        self.provinces = {"jawa barat": "12", "banten": "16"}
        self.regencies = {"12": {"bandung": "160", "bogor": "162"}, "16": {"tangerang": "265"}}

    def subcategory_id(self, category_id, name):
        return self.subcategories.get(category_id, {}).get((name or "").lower())

    def province_id(self, name):
        return self.provinces.get((name or "").lower())

    def regency_id(self, province_id, name):
        return self.regencies.get(province_id, {}).get((name or "").lower())


def test_meta_is_resolved_from_title_and_list_city():
    ref = FakeRef()
    taxonomy = reclean.Taxonomy(
        {"categories": [{"name": "Retail & Perdagangan", "subcategories": ["Kasir", "Sales Promoter", "Staf Toko"]}]},
        {"subcategories": {"Kasir": ["kasir", "cashier"], "Sales Promoter": ["spg", "sales promotor"]}},
    )
    form = {"category_id": "14", "province_id": "12", "title": "Cashier (Kasir)-kode: Ca-04",
            "subcategory_id": "", "regency_id": ""}
    out = reclean.resolve_meta(form, {"location": "Bogor"}, ref, taxonomy)
    assert out["subcategory_id"] == "113" and out["regency_id"] == "162"
    # The list shows the province when there is no city: leave regency empty, never guess.
    assert reclean.resolve_meta(form, {"location": "Jawa Barat"}, ref, taxonomy)["regency_id"] == ""
    # A title with no dictionary hit falls back to the closest name inside the category.
    fuzzy = reclean.resolve_meta(dict(form, title="Staff Toko Bangunan"), {"location": "Bandung"}, ref, taxonomy)
    assert fuzzy["subcategory_id"] == "117" and fuzzy["regency_id"] == "160"
    # A dictionary hit in another category is not forced into this one.
    other = reclean.resolve_meta(dict(form, category_id="22", title="Kasir"), {"location": "Bandung"}, ref, taxonomy)
    assert other["subcategory_id"] == ""
