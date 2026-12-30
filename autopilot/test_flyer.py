"""python -m pytest -q autopilot/test_flyer.py -- flyers sent to the bot: album, dup checks, edits, buttons."""
import io
import json

import pytest

import flyer


class FakeTG:
    chat, token = "42", "T"

    def __init__(self):
        self.calls, self.next_id = [], 100

    def _call(self, method, **params):
        self.calls.append((method, params))
        if method == "getFile":
            return {"result": {"file_path": "photos/x.jpg"}}
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def send(self, text):
        return self._call("sendMessage", text=text)["result"]["message_id"]

    def texts(self):
        return [p.get("text", "") for m, p in self.calls if m == "sendMessage"]

    def buttons(self):
        for m, p in reversed(self.calls):
            if m == "sendMessage" and p.get("reply_markup"):
                return [b for row in json.loads(p["reply_markup"])["inline_keyboard"] for b in row]
        return []


@pytest.fixture
def fly(tmp_path, monkeypatch):
    monkeypatch.setattr(flyer, "FLY", tmp_path / "flyer")
    monkeypatch.setattr(flyer, "_download", lambda tg, fid: _jpeg(fid))
    monkeypatch.setattr(flyer, "render_deskripsi", lambda r: "DESK " + (r.get("judul_pekerjaan") or ""))
    return tmp_path


def _jpeg(seed: str, quality: int = 90) -> bytes:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (400, 600), "white")
    d = ImageDraw.Draw(im)
    for i, ch in enumerate(seed * 8):
        d.rectangle([20 + (i * 37) % 340, 20 + (ord(ch) * 13 + i * 29) % 540, 60 + (i * 37) % 340,
                     60 + (ord(ch) * 13 + i * 29) % 540], fill=(ord(ch) % 255, 40, 90))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def photo(mid, fid, caption=None, group="g1"):
    m = {"message_id": mid, "chat": {"id": 42}, "photo": [{"file_id": "s"}, {"file_id": fid}], "media_group_id": group}
    if caption:
        m["caption"] = caption
    return m


RECORDS = [
    {"position_index": 1, "judul_pekerjaan": "Staff Packing", "perusahaan": "PT Maju Jaya", "pendidikan": "SMA/SMK",
     "persyaratan": ["Pendidikan minimal SMA/SMK", "Teliti dan cekatan"], "tugas": [], "benefit": [], "lokasi": [],
     "kontak": ["081234567890"], "berkas": [], "informasi_tambahan": []},
    {"position_index": 2, "judul_pekerjaan": "Admin Gudang", "perusahaan": "PT Maju Jaya", "pendidikan": "SMA/SMK",
     "persyaratan": ["Pendidikan minimal SMA/SMK", "Menguasai Excel"], "tugas": [], "benefit": [], "lokasi": [],
     "kontak": [], "berkas": [], "informasi_tambahan": []},
]
PACKING = "Dan untuk packing pendidikan tidak perlu dicantumkan non pendidikan pun bisa jika bisa packing"


def test_an_album_becomes_one_job_sealed_after_a_quiet_spell(fly, monkeypatch):
    tg, started = FakeTG(), []
    flyer.receive(tg, [photo(1, "a", caption="https://www.instagram.com/p/ABC/ lokasi Bandung"), photo(2, "b")])
    assert flyer.collecting()
    assert not flyer.seal(tg, lambda: started.append(1))            # too soon
    monkeypatch.setattr(flyer, "now", lambda: 10 ** 12)
    assert flyer.seal(tg, lambda: started.append(1))
    job = flyer.jobs()[0]
    assert job["status"] == "new" and job["images"] == ["img-01.jpg", "img-02.jpg"] and started == [1]
    assert "instagram.com/p/ABC" in job["caption"] and not flyer.collecting()
    assert "2 gambar diterima" in tg.texts()[-1]


def test_selesai_seals_now_and_a_non_image_file_is_refused(fly):
    tg = FakeTG()
    flyer.receive(tg, [{"message_id": 1, "chat": {"id": 42}, "document": {"file_id": "d", "mime_type": "application/pdf"}}])
    assert "cuma bisa baca flyer berupa gambar" in tg.texts()[-1] and not flyer.collecting()
    flyer.receive(tg, [photo(2, "a")])
    assert flyer.on_text(tg, {"text": "/selesai", "chat": {"id": 42}}, lambda: None)
    assert flyer.jobs()[0]["status"] == "new"


def test_someone_elses_photo_is_ignored(fly):
    tg = FakeTG()
    flyer.receive(tg, [{**photo(1, "a"), "chat": {"id": 7}}])
    assert not flyer.collecting() and not tg.calls


def test_the_same_flyer_resaved_is_found_and_another_flyer_is_not(tmp_path):
    a, b, c = tmp_path / "a.jpg", tmp_path / "b.jpg", tmp_path / "c.jpg"
    a.write_bytes(_jpeg("lowongan"))
    b.write_bytes(_jpeg("lowongan", quality=40))        # re-compressed copy, other bytes
    c.write_bytes(_jpeg("zzqq"))
    fa, fb, fc = flyer.fingerprint(a), flyer.fingerprint(b), flyer.fingerprint(c)
    assert fa["sha"] != fb["sha"] and flyer.same_image(fa, fb)
    assert not flyer.same_image(fa, fc)


def test_image_hits_name_the_instagram_post_and_what_portal_has(fly, monkeypatch):
    monkeypatch.setattr(flyer, "portal_titles", lambda url: ["Staff Packing"] if url else [])
    fp = {"sha": "x", "dh": 0b1010}
    job = {"id": "f1", "hashes": [fp]}
    hits = flyer.image_hits(job, [], {"abc.img": {"sha": "y", "dh": 0b1011}},
                            {"abc.img": {"url": "https://www.instagram.com/p/P1/", "account": "loker", "date": "2026-12-06"}})
    assert len(hits) == 1 and "P1" in hits[0] and "sudah di portal: Staff Packing" in hits[0]


def test_text_hits_find_the_same_words_in_a_scraped_post(fly):
    words = " ".join(f"kata{i}" for i in range(30))
    hits = flyer.text_hits(words, "f1", {"x.img": {"url": "https://www.instagram.com/p/Q/", "ocr": words + " tambahan"}})
    assert hits and "instagram.com/p/Q/" in hits[0]
    assert not flyer.text_hits("terlalu sedikit kata", "f1", {})


def test_the_packing_instruction_becomes_three_checked_operations():
    raw = [
        {"posisi": 1, "field": "pendidikan", "aksi": "ubah", "baru": "SMP"},
        {"posisi": 1, "field": "persyaratan", "aksi": "hapus", "lama": "Pendidikan min. SMA/SMK"},   # close enough
        {"posisi": 1, "field": "persyaratan", "aksi": "tambah",
         "baru": "Terbuka untuk semua latar belakang pendidikan, yang penting bisa packing"},
    ]
    ops, refused = flyer.check_ops(raw, RECORDS, PACKING, "")
    assert refused == [] and [o["aksi"] for o in ops] == ["ubah", "hapus", "tambah"]
    assert ops[1]["lama"] == "Pendidikan minimal SMA/SMK"         # the item as it is in the draft
    assert all(o["posisi"] == 1 for o in ops)                       # Admin Gudang untouched


def test_unsafe_operations_are_refused():
    raw = [
        {"posisi": 1, "field": "pendidikan", "aksi": "ubah", "baru": "Tanpa pendidikan"},
        {"posisi": 2, "field": "persyaratan", "aksi": "hapus", "lama": "Bisa menyetir truk"},
        {"posisi": 1, "field": "no_telepon", "aksi": "ubah", "baru": "089999999999"},
        {"posisi": 9, "field": "tugas", "aksi": "tambah", "baru": "x"},
        {"posisi": 1, "field": "status", "aksi": "ubah", "baru": "clean"},
        {"posisi": 1, "field": "sumber_url", "aksi": "ubah", "baru": "https://karangan.com/x"},
    ]
    ops, refused = flyer.check_ops(raw, RECORDS, "ubah ya", "flyer 081234567890")
    assert ops == [] and len(refused) == 6


def test_a_number_from_the_owner_or_the_flyer_is_accepted_and_semua_reaches_every_position():
    ops, _ = flyer.check_ops([{"posisi": 1, "field": "no_telepon", "aksi": "ubah", "baru": "+62 812-3456-7890"}],
                             RECORDS, "nomornya 0812 3456 7890", "")
    assert ops and ops[0]["baru"] == "+62 812-3456-7890"
    ops, _ = flyer.check_ops([{"posisi": "semua", "field": "benefit", "aksi": "tambah", "baru": "BPJS"}],
                             RECORDS, "semua dapat BPJS", "")
    assert [o["posisi"] for o in ops] == [1, 2]


def test_apply_changes_only_the_named_position_and_rerenders_its_description(fly):
    records = json.loads(json.dumps(RECORDS))
    ops, _ = flyer.check_ops([{"posisi": 1, "field": "persyaratan", "aksi": "ganti", "lama": "Teliti dan cekatan",
                               "baru": "Teliti"}], records, "", "")
    assert flyer.apply_ops(records, ops) == {1}
    assert records[0]["persyaratan"] == ["Pendidikan minimal SMA/SMK", "Teliti"] and records[0]["deskripsi"]
    assert records[1] == RECORDS[1]
    assert "− Teliti dan cekatan" in flyer.describe_ops(ops, records)


def _job(fly, status, **extra):
    job = {"id": "f1", "status": status, "images": [], "msgs": [5], "caption": "", **extra}
    flyer.save_job(job)
    return job


def test_buttons_are_checked_against_the_question_they_belong_to(fly):
    tg, started = FakeTG(), []
    _job(fly, "dup_wait", ask={"id": "t1", "kind": "dup"}, resume="prep")
    cq = {"id": "c", "data": "fl:f1:old:go", "message": {"chat": {"id": 42}, "message_id": 9}}
    assert flyer.on_callback(tg, cq, lambda: started.append(1)) and not started
    assert flyer.on_callback(tg, {**cq, "data": "fl:f1:t1:go"}, lambda: started.append(1)) and started == [1]
    assert flyer.on_callback(tg, {**cq, "data": "good:1"}, lambda: None) is False     # the assistant's own button
    runner = flyer.Runner(tg, "py", dict)
    monkey_status = []
    runner.do_prep = lambda job: monkey_status.append(job["status"])
    runner.step(flyer.load_job("f1"))
    assert flyer.load_job("f1")["status"] == "prep" and monkey_status == ["prep"]


def test_a_reply_to_the_draft_is_an_edit_and_other_texts_go_to_the_assistant(fly):
    tg, started = FakeTG(), []
    _job(fly, "draft")
    assert flyer.on_text(tg, {"text": PACKING, "reply_to_message": {"message_id": 5}}, lambda: started.append(1))
    assert started == [1] and list((flyer.FLY / "f1" / "req").glob("*.json"))
    assert flyer.on_text(tg, {"text": "halo bot"}, lambda: None) is False


def test_editing_shows_the_change_and_waits_for_the_button(fly, monkeypatch):
    tg = FakeTG()
    job = _job(fly, "draft")
    flyer._request("f1", "edit", text=PACKING)
    runner = flyer.Runner(tg, "py", dict)
    monkeypatch.setattr(runner, "records", lambda job: json.loads(json.dumps(RECORDS)))
    monkeypatch.setattr(flyer, "_groq", lambda messages: {"ringkasan": "pendidikan packing dibebaskan", "ops": [
        {"posisi": 1, "field": "pendidikan", "aksi": "ubah", "baru": "SMP"}]})
    runner.step(flyer.load_job("f1"))
    runner.step(flyer.load_job("f1"))
    job = flyer.load_job("f1")
    assert job["status"] == "edit_wait" and job["ops"][0]["baru"] == "SMP"
    assert "[1] Staff Packing · pendidikan: SMA/SMK → SMP" in tg.texts()[-1]
    assert [b["text"] for b in tg.buttons()] == ["✅ Terapkan", "❌ Batal"]


def test_an_unclear_instruction_gets_a_question_not_a_guess(fly, monkeypatch):
    tg = FakeTG()
    _job(fly, "draft")
    flyer._request("f1", "edit", text="yang gudang gajinya naik")
    runner = flyer.Runner(tg, "py", dict)
    monkeypatch.setattr(runner, "records", lambda job: RECORDS)
    monkeypatch.setattr(flyer, "_groq", lambda m: {"pertanyaan": "Naik jadi berapa, Kak?", "ops": []})
    runner.step(flyer.load_job("f1"))
    runner.step(flyer.load_job("f1"))
    assert flyer.load_job("f1")["status"] == "draft" and "Naik jadi berapa" in tg.texts()[-1]


def test_render_deskripsi_uses_the_cleaners_template():
    import importlib
    real = importlib.reload(flyer).render_deskripsi          # the fixture's stand-in is gone again
    text = real({"judul_pekerjaan": "Staff Packing", "benefit": ["BPJS"], "kontak": ["0812"]})
    assert text.startswith("WE ARE HIRING!\nStaff Packing") and "BPJS" in text and text.endswith("0812")
