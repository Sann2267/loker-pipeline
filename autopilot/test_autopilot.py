"""python -m pytest -q autopilot/ (any Python 3.11+, no extra packages)."""
import datetime as dt
import io
import json

import pytest

import autopilot as ap


def test_whatsapp_goes_out_monday_to_saturday_nine_to_four_wib():
    monday = dt.datetime(2026, 12, 7, 9, 0, tzinfo=ap.WIB)
    assert ap.wa_due(monday)
    assert not ap.wa_due(monday.replace(hour=8, minute=59))
    assert not ap.wa_due(monday.replace(hour=16))
    assert ap.wa_due(dt.datetime(2026, 12, 12, 15, 59, tzinfo=ap.WIB))       # Saturday
    assert not ap.wa_due(dt.datetime(2026, 12, 13, 10, 0, tzinfo=ap.WIB))    # Sunday


def test_pick_takes_the_four_codes_and_reports_their_notes():
    tsv = ("no\tkelengkapan\tjudul\tperusahaan\tprovinsi_id\tno_wa\tsumber\tcatatan\n"
           "1\tdblp\tKasir\tToko A\tAceh\t0812\thttps://i/p/A/\t\n"
           "2\td-lp\tStaff Ppic\tPT B\tDki Jakarta\t0899\thttps://i/p/B/\ttugas berisi baris bukan tugas: x\n"
           "3\t--lp\tSopir\tPT C\tBali\t0811\thttps://i/p/C/\t\n"
           "4\t-blp\tKoki\tResto D\tBali\t0813\thttps://i/p/D/\t\n")
    picks, noted, per_code = ap.pick_rows(tsv)
    assert picks == [{"source_url": "https://i/p/A/", "title": "Kasir"},
                     {"source_url": "https://i/p/B/", "title": "Staff Ppic"},
                     {"source_url": "https://i/p/D/", "title": "Koki"}]
    assert noted == ["Staff Ppic — PT B: tugas berisi baris bukan tugas: x"]
    assert per_code == {"dblp": 1, "db-p": 0, "d-lp": 1, "-blp": 1}


def test_clean_alerts_quota_404_and_budget_but_not_a_busy_minute():
    log = ("gemini/gemini-3.5-flash-lite: jatah habis, istirahat 912 menit\n"
           'qwen/qwen3.6-27b: HTTP 404: {"error":{"code":"model_not_found"}}\n'
           "groq/x: HTTP 429: slow down\n"
           "LLM: 9 panggilan | vision 3 (fallback teks 2) | BUDGET HABIS\n")
    keys = [k for k, _ in ap.clean_alerts(log)]
    assert keys == ["quota:gemini/gemini-3.5-flash-lite", "http:qwen/qwen3.6-27b:404", "budget"]


def test_clean_summary_adds_up_the_provinces():
    log = ("Aceh                   46 loker |   69 siap entry |    7 review\n"
           "                     -> Lainnya/Lainnya: -\n"
           "Sumatera Utara         40 loker |   10 siap entry |   43 review\n"
           "LLM: 2 panggilan | vision 2 (fallback teks 3) | nomor\n")
    assert ap.clean_summary(log) == {"provinsi": 2, "loker": 86, "siap": 79, "fallback": 3}


def test_ringkasan_line_of_wa_confirm():
    assert ap.ringkasan("x\nRINGKASAN terkirim=3 tidak_terdaftar=1 gagal=0 hari_ini=4 halt=-\n") == {
        "terkirim": "3", "tidak_terdaftar": "1", "gagal": "0", "hari_ini": "4", "halt": "-"}


@pytest.fixture
def box(tmp_path, monkeypatch):
    """autopilot pointed at an empty tree, with Telegram and the children faked."""
    for name in ("LS", "KA", "STATE", "LOGS", "INBOX"):
        monkeypatch.setattr(ap, name, tmp_path / name.lower())
    sent, outputs = [], []
    monkeypatch.setattr(ap.tg, "send", sent.append)
    monkeypatch.setattr(ap, "seconds_to_gemini_reset", lambda: 100)

    def fake_run(args, cwd, log_path, what, timeout_h=12.0, watch=None):
        text = outputs.pop(0)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(text, encoding="utf-8")
        return 0, text
    monkeypatch.setattr(ap, "run", fake_run)
    return sent, outputs


def test_clean_repeats_on_budget_then_waits_for_the_reset_then_publishes(box):
    sent, outputs = box
    ap.save_batch({"date": "2026-12-07", "step": "clean", "tag": "pass", "pass": 1, "fails": 0})
    outputs += ["Aceh  5 loker |  4 siap entry\nLLM: | vision 1 (fallback teks 0) | BUDGET HABIS\n",
                "Aceh  5 loker |  4 siap entry\nLLM: | vision 1 (fallback teks 2)\n",
                "Aceh  5 loker |  5 siap entry\nLLM: | vision 3 (fallback teks 0)\n"]
    ap.advance_batches()                                   # pass 1: budget ran out
    assert ap.load_json(ap.batch_path("2026-12-07"), {})["pass"] == 2
    ap.advance_batches()                                   # pass 2: two posts fell back to text
    st = ap.load_json(ap.batch_path("2026-12-07"), {})
    assert (st["step"], st["tag"], st["pass"]) == ("wait_reset", "vision", 1)
    ap.advance_batches()                                   # before the reset: nothing runs
    assert outputs and len(outputs) == 1
    st["wait_until"] = 0
    ap.save_batch(st)
    ap.advance_batches()                                   # after it: the vision pass
    assert ap.load_json(ap.batch_path("2026-12-07"), {})["step"] == "publish"
    steps = [t for t in sent if not t.startswith("🧹 Clean batch")]     # not the progress message
    assert "vision setelah kuota Gemini reset" in steps[1] and "clean vision selesai" in steps[2]


def test_a_failing_step_is_retried_then_parked(box, monkeypatch):
    sent, _ = box
    monkeypatch.setattr(ap, "run", lambda *a, **k: (1, "Traceback (most recent call last):\nBoom\n"))
    st = {"date": "2026-12-07", "step": "clean", "tag": "pass", "pass": 1, "fails": 0}
    for _ in range(3):
        st["retry_at"] = 0
        ap.step_clean(st)
    assert st["step"] == "error" and st["failed_step"] == "clean"
    assert "gagal 3 kali" in sent[-1]


def test_the_log_watcher_waits_for_whole_lines(tmp_path):
    log, got = tmp_path / "clean.log", []
    log.write_bytes(b"gemini/m: jatah ha")                     # the child is mid-line
    offset = ap._watch(log, 0, got.append)
    assert (offset, got) == (0, [])
    with open(log, "ab") as f:
        f.write(b"bis, istirahat 912 menit\nnext")
    ap._watch(log, offset, got.append)
    assert [k for k, _ in ap.clean_alerts(got[0])] == ["quota:gemini/m"]


def test_pagefile_ceiling_only_counts_a_set_maximum():
    assert ap.pagefile_max_mb(["C:\\pagefile.sys 6144 8192"]) == 8192
    assert ap.pagefile_max_mb(["?:\\pagefile.sys"]) == 0            # Windows-managed: no known ceiling
    assert ap.pagefile_max_mb(["C:\\pagefile.sys 0 0"]) == 0


def test_first_login_waits_for_a_test_message_to_the_owner(box, monkeypatch):
    sent, outputs = box
    monkeypatch.setattr(ap.tg, "commands", lambda: ["/teswa@contoh_bot 0813 9876 5432"])
    assert ap.answer_commands() == "/teswa 0813 9876 5432"  # spaces in the number are kept
    monkeypatch.setattr(ap.tg, "commands", lambda: ["/teswa 081398765432", "/teswa"])
    assert ap.answer_commands() == "/teswa 081398765432" and "Format" in sent[-1]
    outputs += ["LOGIN OK\n", "TES pesan utama ke +6281398765432: sent\n"]
    ap.wa_login()
    assert ap.load_json(ap.STATE / "wa.json", {})["paused"] == ap.WA_UNTESTED and "/teswa" in sent[-1]
    ap.wa_test("081398765432")
    wa = ap.load_json(ap.STATE / "wa.json", {})
    assert wa["tested"] and "paused" not in wa and "aktif" in sent[-1]
    outputs.append("LOGIN OK\n")
    ap.wa_login()                                            # a later re-login: no new test needed
    assert "paused" not in ap.load_json(ap.STATE / "wa.json", {})


def test_the_listener_files_only_the_owners_texts_for_the_tick(box, monkeypatch):
    monkeypatch.setattr(ap.tg, "chat", "42")
    msgs = [{"message_id": 9, "chat": {"id": 42}, "text": "/status"},
            {"message_id": 10, "chat": {"id": 7}, "text": "/loginwa"},       # a stranger
            {"message_id": 11, "chat": {"id": 42}, "text": "/teswa 0813"}]
    assert ap.file_commands(msgs)
    assert ap.tg.commands() == ["/status", "/teswa 0813"]
    assert ap.tg.commands() == []                                          # read once
    assert not ap.file_commands([{"message_id": 12, "chat": {"id": 7}, "text": "hi"}])


def test_each_new_qr_replaces_the_picture_in_one_telegram_message(box, monkeypatch):
    sent, _ = box
    shots = []
    monkeypatch.setattr(ap.tg, "photo", lambda png, caption, edit=None: shots.append((png, edit)) or 77)
    monkeypatch.setattr(ap.tg, "_call", lambda method, **kw: shots.append((method, kw["message_id"])))

    def fake_run(args, cwd, log_path, what, timeout_h=12.0, watch=None):
        qr = ap.KA / "out" / "wa-qr.png"
        qr.parent.mkdir(parents=True, exist_ok=True)
        for n, png in enumerate([b"qr1", b"qr2"]):
            qr.write_bytes(png)
            import os
            os.utime(qr, (n + 1, n + 1))
            watch("PERLU LOGIN\n")
            watch("PERLU LOGIN\n")                  # same QR: nothing sent
        return 0, "LOGIN OK\n"
    monkeypatch.setattr(ap, "run", fake_run)
    ap.wa_login()
    assert shots == [(b"qr1", None), (b"qr2", 77), ("deleteMessage", 77)]
    assert not (ap.KA / "out" / "wa-qr.png").exists() and "/teswa" in sent[-1]


def test_photo_is_a_multipart_upload(monkeypatch):
    got = {}

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def fake_open(req, timeout, context):
        got["body"], got["type"], got["url"] = req.data, req.headers["Content-type"], req.full_url
        return Resp(b'{"ok": true, "result": {"message_id": 5}}')
    monkeypatch.setattr(ap.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(ap.tg, "token", "T")
    monkeypatch.setattr(ap.tg, "chat", "42")
    assert ap.tg.photo(b"\x89PNG", "cap") == 5
    assert got["url"].endswith("/sendPhoto") and got["type"].startswith("multipart/form-data; boundary=")
    assert b'name="photo"\r\n\r\nattach://pic' in got["body"] and b"\x89PNG" in got["body"]
    assert ap.tg.photo(b"\x89PNG", "cap", edit=9) == 9 and got["url"].endswith("/editMessageMedia")


@pytest.mark.skipif(ap.os.name == "nt", reason="process groups are POSIX")
def test_kill_tree_takes_the_grandchildren_too():
    import subprocess
    proc = subprocess.Popen(["sh", "-c", "sleep 300 & sleep 300"], start_new_session=True)   # as run() starts it
    ap.kill_tree(proc)
    with pytest.raises(ProcessLookupError):      # the background sleep (Chrome's stand-in) is gone as well
        ap.os.killpg(proc.pid, 0)


def test_clean_progress_is_one_message_edited_and_quota_is_no_message_of_its_own(box, monkeypatch):
    sent, _ = box
    edits = []
    monkeypatch.setattr(ap.tg, "send", lambda text: sent.append(text) or 77)
    monkeypatch.setattr(ap.tg, "edit", lambda mid, text: edits.append((mid, text)))
    monkeypatch.setattr(ap, "memory", lambda: (36, 5000))
    board = ap.CleanBoard("🧹 Clean batch 2026-12-06 · pass 2")
    board("[LLM] vision: gemini/a-lite, zai/glm (gambar flyer dari cache OCR)\n[PROV 1/35] Aceh | token 0\n")
    board("gemini/a-lite: jatah habis, istirahat 600 menit\n"
          "Aceh                   46 loker |   20 siap entry |    7 review\n[PROV 2/35] Bali | token 81234\n")
    board.shown = 0                                        # a minute later
    board('zai/glm: HTTP 500: {"error":"boom"}\n')
    assert len(sent) == 2 and sent[1].startswith("❗") and "500" in sent[1]   # the error, on its own
    assert "Provinsi: 1/35 (sedang: Aceh)" in sent[0]
    mid, text = edits[-1]
    assert mid == 77 and "Provinsi: 2/35 (sedang: Bali)" in text and "Loker: 46 diproses · 20 siap entry" in text
    assert "a-lite ⏸ s/d" in text and "glm ✅" in text and "Token: 0.08 jt · RAM 36%" in text
    board.render(end="selesai ✅")
    assert "Provinsi: selesai ✅" in edits[-1][1]


def test_only_status_loginwa_teswa_go_to_the_tick(box, monkeypatch):
    monkeypatch.setattr(ap.tg, "chat", "42")
    msgs = [{"message_id": 1, "chat": {"id": 42}, "text": "cek log clean dong"},
            {"message_id": 2, "chat": {"id": 42}, "text": "/ingat PT X itu penipu"},
            {"message_id": 3, "chat": {"id": 42}, "text": "/STATUS@contoh_bot"}]
    assert ap.file_commands(msgs)
    assert ap.tg.commands() == ["/STATUS@contoh_bot"]


def test_out_of_strong_models_waits_for_the_reset_then_runs_the_next_pass(box):
    sent, outputs = box
    ap.save_batch({"date": "2026-12-07", "step": "clean", "tag": "pass", "pass": 1, "fails": 0})
    outputs += ["[PROV 20/35] Lampung | token 2000\nMODEL KUAT HABIS: semua model dengan skor >= 50 sedang istirahat\n"
                "Lampung  5 loker |  1 siap entry\nLLM: | vision 9 (fallback teks 0) | MODEL KUAT HABIS\n",
                "Aceh  5 loker |  5 siap entry\nLLM: | vision 3 (fallback teks 0)\n"]
    ap.advance_batches()
    st = ap.load_json(ap.batch_path("2026-12-07"), {})
    assert (st["step"], st["tag"], st["pass"]) == ("wait_reset", "pass", 2)
    assert "20/35 (Lampung)" in sent[-1] and "skor ≥ 50" in sent[-1]
    ap.advance_batches()                                   # before the reset: nothing
    assert len(outputs) == 1
    st["wait_until"] = 0
    ap.save_batch(st)
    ap.advance_batches()
    assert ap.load_json(ap.batch_path("2026-12-07"), {})["step"] == "publish"


def test_wa_report_explains_each_failure():
    log = """[1/3] RHE Group -- Sensei -- +62883123540
    nomor tidak terdaftar di WhatsApp -- dicatat, tidak dicoba lagi
[2/3] Hilo Kurir Kampus -- Kurir -- +628981159081
    GAGAL: WaUntrusted: WhatsApp bertanya 'Percaya orang ini?' (peringatan nomor tak dikenal)
[3/3] Kredit Plus -- CRO | Field Collector -- +6282121583565
    GAGAL: WaFailed: chat tidak terbuka atau teks tidak terisi dalam 75 dtk
[4/4] Toko A -- Kasir -- +628111
    terkirim (sent)"""
    lines = ap.wa_failures(log)
    assert len(lines) == 3
    assert lines[0].startswith("• RHE Group (+62883123540): nomor ini tidak terdaftar")
    assert "Lanjutkan obrolan" in lines[1] and "Hilo Kurir Kampus" in lines[1]
    assert "75 detik" in lines[2] and "Dicoba lagi otomatis" in lines[2]


def test_wa_warning_report_lists_the_vacancy_and_its_flyer():
    log = """[1/2] Hilo Kurir Kampus -- Kurir -- +628981159081
    terkirim (sent)
    PERINGATAN WA: 'Percaya orang ini?' -> Lanjutkan diklik | lokasi: Parepare | link: https://www.instagram.com/p/DgRRJRiTM6y/ https://portal.example/job-preview?uuid=x https://portal.example/mobile/company/login
[2/2] Toko A -- Kasir -- +628111
    terkirim (sent)"""
    msg = ap.wa_warnings(log)
    assert msg.count("• ") == 1 and "Hilo Kurir Kampus (+628981159081)" in msg
    assert "Lokasi: Parepare" in msg and "Flyer IG: https://www.instagram.com/p/DgRRJRiTM6y/" in msg
    assert "Preview portal: https://portal.example/job-preview?uuid=x" in msg and "company/login" not in msg
    assert ap.wa_warnings("[1/1] A -- B -- +62811\n    terkirim (sent)") == ""


def test_ocr_share_counts_posts_whose_ocr_read_text(tmp_path, monkeypatch):
    monkeypatch.setattr(ap, "LS", tmp_path)
    d = tmp_path / "data" / "processed" / "2026-12-13"
    d.mkdir(parents=True)
    recs = [{"image_urls": ["u"], "ocr_status": "ok"}, {"image_urls": ["u"], "ocr_status": "failed"},
            {"image_urls": ["u"], "ocr_status": "failed"}, {"image_urls": [], "ocr_status": "skipped"}]
    (d / "Aceh.json").write_text(json.dumps({"records": recs}), encoding="utf-8")
    assert ap.ocr_share("2026-12-13") == (1, 3)
