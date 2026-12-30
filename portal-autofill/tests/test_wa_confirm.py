"""The WhatsApp confirmation queue: the marketer row parsed, numbers
normalised, one message per employer in portal's own wording, the daily
record. No network."""
from __future__ import annotations

import datetime as _dt
from urllib.parse import unquote

import argparse
import json

from src import wa_confirm
from src.wa_confirm import (FOLLOWUP_TEXT, NOT_ON_WHATSAPP, build_queue, posted_at, too_old, chat_url, compose, parse_row, parse_rows,
                            sent_today, to_e164)

ROW = """<tr> <td>1</td> <td style="min-width:200px;"> <div style="font-weight:700;color:var(--gray-900);margin-bottom:.2rem;">Dishwasher / Cleaning Service</div> <div style="font-size:.78rem;color:#374151;font-weight:600;">Ayam Lengkuas Sinarsiang</div> <div style="font-size:.75rem;color:var(--gray-400);">Medan</div> <div style="display:flex;align-items:center;gap:.5rem;margin-top:.2rem;"> <span style="font-size:.73rem;color:var(--gray-400);">10 Sep 2026</span> <a href="https://www.instagram.com/p/DdD8ZemzlsI/" target="_blank" class="btn btn-outline btn-sm">Sumber</a> </div> </td> <td style="min-width:150px;"> <div style="font-weight:600;font-size:.83rem;color:#111827;">HRD</div> <div style="font-size:.75rem;color:var(--gray-400);">contoh.perusahaan@portal.example</div> <div style="font-size:.75rem;"><a href="https://wa.me/085308432953" target="_blank" style="color:#16a34a;text-decoration:none;">085308432953</a></div> </td> <td style="min-width:140px;"> <span style="border-radius:20px;padding:.2rem .7rem;">Menunggu Review</span> <div style="margin-top:.4rem;"> <button type="button" onclick="openEvModal(10423, &quot;Dishwasher&quot;, &quot;95bc&quot;)">Add Evidence</button> </div> </td> <td> <div class="table-actions"> <a href="https://portal.example/job-preview?uuid=00000000-0000-0000-0000-000000000001&amp;token=abc123" target="_blank" class="btn btn-outline btn-sm">Detail</a> <a href="https://portal.example/marketer/job-edit?uuid=00000000-0000-0000-0000-000000000001" class="btn btn-info btn-sm">Edit</a> <button type="button" class="btn btn-outline btn-sm copy-url-btn" data-url="https://portal.example/job-preview?uuid=00000000-0000-0000-0000-000000000001&amp;token=abc123" data-source="https://www.instagram.com/p/DdD8ZemzlsI/" data-login-email="contoh.perusahaan@portal.example" data-login-pass="CONTOHPASS" data-status="PENDING" onclick="copyJobUrl(this)">Message</button> <form method="POST" style="display:inline;"> <input type="hidden" name="csrf_token" value="3270"> <input type="hidden" name="job_id" value="10423"> <button type="submit" name="delete_job" class="btn btn-danger btn-sm">Hapus</button> </form> </div> </td> </tr>"""


def _row(**over):
    base = parse_row(ROW)
    base.update(over)
    return base


def test_parse_row_reads_every_field_the_message_needs():
    r = parse_row(ROW)
    assert r["job_id"] == "10423" and r["uuid"] == "00000000-0000-0000-0000-000000000001"
    assert r["title"] == "Dishwasher / Cleaning Service" and r["company_name"] == "Ayam Lengkuas Sinarsiang"
    assert r["location"] == "Medan" and r["entered"] == "2026-09-10"
    assert r["pic_name"] == "HRD" and r["pic_email"] == "contoh.perusahaan@portal.example"
    assert r["phone_raw"] == "085308432953" and r["status_text"] == "Menunggu Review" and r["status_code"] == "PENDING"
    assert r["preview_url"].endswith("&token=abc123") and r["login_pass"] == "CONTOHPASS"
    assert parse_rows("<table><tr><th>NO</th></tr>" + ROW + "</table>")[0]["job_id"] == "10423"


def test_to_e164_accepts_only_indonesian_mobiles():
    assert to_e164("085308432953") == "6285308432953"
    assert to_e164("+62 853-0843-2953") == "6285308432953"
    assert to_e164("853 0843 2953") == "6285308432953"
    assert to_e164("0274-123456") is None            # a landline
    assert to_e164("12345") is None and to_e164("") is None


def test_compose_is_portals_own_wording_with_every_preview():
    a = _row()
    b = _row(title="Kasir", preview_url="https://portal.example/job-preview?uuid=2&token=x", source_url="https://www.instagram.com/p/OTHER/")
    msg = compose([a, b], "Tim Portal")
    assert msg.startswith("Halo Kak, perkenalkan saya Tim Portal dari portal.example\n\n")
    assert "di https://www.instagram.com/p/DdD8ZemzlsI/, https://www.instagram.com/p/OTHER/ ke website portal.example" in msg
    assert "Preview lowongannya:\nhttps://portal.example/job-preview?uuid=00000000-0000-0000-0000-000000000001&token=abc123\nhttps://portal.example/job-preview?uuid=2&token=x\n\n" in msg
    assert "Username : contoh.perusahaan@portal.example\nPassword : CONTOHPASS\n\n" in msg
    assert msg.endswith("Terima kasih atas waktu dan perhatiannya 🙏")
    assert "Username" not in compose([_row(login_email="")])


def test_chat_url_carries_the_text_intact():
    url = chat_url("6285308432953", "Halo Kak,\n\nlink: https://portal.example/x?a=1&b=2 🙏", "web")
    assert url.startswith("https://web.whatsapp.com/send?phone=6285308432953&text=")
    assert unquote(url.split("text=", 1)[1]) == "Halo Kak,\n\nlink: https://portal.example/x?a=1&b=2 🙏"
    assert chat_url("62", "x", "desktop").startswith("whatsapp://send?phone=62&text=")


def test_build_queue_groups_by_number_and_skips_what_it_must():
    rows = [
        _row(),
        _row(title="Kasir", job_id="2"),                                            # same employer, same number
        _row(title="Barista", job_id="3", company_name="Kopi Lain", phone_raw="0812-1111-2222"),
        _row(title="Admin", job_id="4", company_name="Toko A", phone_raw="0813 0779 5788"),
        _row(title="Admin", job_id="5", company_name="Toko B", phone_raw="0813 0779 5788"),  # one number, two firms
        _row(title="Sopir", job_id="6", status_code="PUBLISHED", status_text="Publish"),
        _row(title="Guru", job_id="7", phone_raw="0274-555555", company_name="Sekolah X"),
        _row(title="Lama", job_id="8", entered="2026-09-01", company_name="Toko Lama", phone_raw="0815 9522 0385"),
    ]
    sent = [{"phone": "6281211112222", "sent_at": "2026-09-09T20:00:00+07:00"}]
    queue, skipped = build_queue(rows, since=_dt.date(2026, 9, 10), sent=sent, max_age_days=0)
    assert [q["company_name"] for q in queue] == ["Ayam Lengkuas Sinarsiang"]
    assert queue[0]["phone"] == "6285308432953" and queue[0]["titles"] == ["Dishwasher / Cleaning Service", "Kasir"]
    assert queue[0]["message"].count("job-preview") == 2
    why = {s["job_id"]: s["why"] for s in skipped}
    assert why["3"] == "sudah pernah dikirimi"
    assert why["4"].startswith("nomor dipakai lebih dari satu perusahaan") and why["5"] == why["4"]
    assert why["6"] == "status PUBLISHED"
    assert why["7"].startswith("nomor tidak valid")
    assert why["8"] == "masuk sebelum 2026-09-10"


def test_sent_today_counts_the_calendar_day():
    sent = [{"sent_at": "2026-09-10T22:10:00+07:00"}, {"sent_at": "2026-09-10T09:00:00+07:00"},
            {"sent_at": "2026-09-09T23:59:00+07:00"}]
    assert sent_today(sent, _dt.date(2026, 9, 10)) == 2


def test_parse_row_keeps_the_sites_row_number():
    assert parse_row(ROW)["no"] == 1


def test_build_queue_honours_a_row_window_and_follows_it_downwards():
    rows = [_row(no=239, job_id="a", company_name="Terlalu Awal", phone_raw="0811 1111 1111"),
            _row(no=240, job_id="b", company_name="Batas Bawah", phone_raw="0812 2222 2222"),
            _row(no=255, job_id="c", company_name="Tengah", phone_raw="0813 6622 7437"),
            _row(no=270, job_id="d", company_name="Batas Atas", phone_raw="0814 4045 3102"),
            _row(no=271, job_id="e", company_name="Terlalu Jauh", phone_raw="0815 5555 5555")]
    queue, skipped = build_queue(rows, rows_range=(240, 270), max_age_days=0)
    assert [q["no"] for q in queue] == [270, 255, 240]          # the list read downwards
    assert {s["job_id"]: s["why"] for s in skipped} == {
        "a": "di luar baris 240-270", "e": "di luar baris 240-270"}


def test_posted_at_reads_the_post_time_off_the_shortcode():
    # Dd8Dt0pTch-: post_id 3998086912241682558, published 2026-10-01 11:32:11 WIB
    assert posted_at("https://www.instagram.com/p/Dd8Dt0pTch-/") == "2026-10-01T11:32:02+07:00"
    assert posted_at("https://www.instagram.com/reel/Dd8Dt0pTch-/")[:10] == "2026-10-01"
    assert posted_at("") is None and posted_at("https://portal.example/x") is None


def test_build_queue_puts_the_newest_vacancy_first():
    # Same entry day; the order must follow the post date, not the company name.
    rows = [_row(job_id="1", company_name="Aaa Lama", phone_raw="0811 1111 1111",
                 source_url="https://www.instagram.com/p/DdD8ZemzlsI/"),         # 2026-09
            _row(job_id="2", company_name="Zzz Baru", phone_raw="0812 2222 2222",
                 source_url="https://www.instagram.com/p/Dd8Dt0pTch-/"),         # 2026-10-01
            _row(job_id="3", company_name="Mmm Tanpa Link", phone_raw="0813 6622 7437", source_url="")]
    queue, _ = build_queue(rows, max_age_days=0)
    assert [q["company_name"] for q in queue] == ["Zzz Baru", "Aaa Lama", "Mmm Tanpa Link"]
    assert queue[0]["posted"].startswith("2026-10-01")


def test_a_number_not_on_whatsapp_costs_no_daily_quota_but_is_never_queued_again():
    """WhatsApp answered "Nomor +62 812-7099-0808 tidak terdaftar" (2026-09-14):
    no message left, so the cap must not count it -- but the number should
    not come back around either."""
    sent = [{"phone": "6285308432953", "sent_at": "2026-09-14T19:00:00+07:00", "channel": "web"},
            {"phone": "6281270990808", "sent_at": "2026-09-14T19:18:00+07:00", "channel": NOT_ON_WHATSAPP}]
    assert sent_today(sent, _dt.date(2026, 9, 14)) == 1
    queue, skipped = build_queue([_row(phone_raw="0812-7099-0808", company_name="Ganesha Operation")], sent=sent, max_age_days=0)
    assert queue == [] and skipped[0]["why"] == "sudah pernah dikirimi"


def test_followup_is_a_separate_short_message_that_says_gratis_up_front():
    """The operator found people stop reading the long first message before
    "gratis" and ask whether it costs anything (2026-09-15). The follow-up is
    its own message, short, and asks for a one-word answer."""
    assert FOLLOWUP_TEXT.startswith("*Sebagai catatan tambahan:*")
    assert "*gratis*" in FOLLOWUP_TEXT and "\"berkenan\" atau \"tidak\"" in FOLLOWUP_TEXT
    assert FOLLOWUP_TEXT.endswith("Terima kasih banyak, Kak!")
    assert len(FOLLOWUP_TEXT) < 600                       # readable on one phone screen
    # It travels as its own click-to-chat link, not appended to the first.
    url = chat_url("6285308432953", FOLLOWUP_TEXT, "web")
    assert unquote(url.split("text=", 1)[1]) == FOLLOWUP_TEXT
    assert FOLLOWUP_TEXT not in compose([_row()])


def test_too_old_follows_the_post_date():
    url = "https://www.instagram.com/p/Dd8Dt0pTch-/"                      # posted 2026-10-01
    assert too_old(url, 14, today=_dt.date(2026, 10, 15)) is None          # 14 days: still in
    assert too_old(url, 14, today=_dt.date(2026, 10, 16)) == "loker lebih dari 14 hari"
    assert too_old("", 14).startswith("umur loker tidak diketahui")
    assert too_old("", 0) is None                                          # 0 = limit off


def test_build_queue_leaves_out_vacancies_older_than_the_limit():
    """2026-10-08: with every fresh number used up, the queue fell through to
    posts from 8-10 September -- openings long filled."""
    rows = [_row(job_id="1", company_name="Baru", phone_raw="0811 1111 1111",
                 source_url="https://www.instagram.com/p/Dd8Dt0pTch-/"),        # 2026-10-01
            _row(job_id="2", company_name="Lama", phone_raw="0812 2222 2222",
                 source_url="https://www.instagram.com/p/DdD8ZemzlsI/"),        # September
            _row(job_id="3", company_name="Tanpa Link", phone_raw="0813 6622 7437", source_url="")]
    queue, skipped = build_queue(rows, today=_dt.date(2026, 10, 8))
    assert [q["company_name"] for q in queue] == ["Baru"]
    why = {s["job_id"]: s["why"] for s in skipped}
    assert why["2"] == "loker lebih dari 14 hari" and why["3"].startswith("umur loker tidak diketahui")


def test_send_skips_a_queue_entry_that_aged_past_the_limit(tmp_path, monkeypatch, capsys):
    old = build_queue([_row()], max_age_days=0)[0][0]                     # a September post
    monkeypatch.setattr(wa_confirm, "QUEUE_PATH", tmp_path / "q.json")
    monkeypatch.setattr(wa_confirm, "SENT_PATH", tmp_path / "s.json")
    (tmp_path / "q.json").write_text(json.dumps([old]), encoding="utf-8")
    opened = []
    monkeypatch.setattr(wa_confirm, "_open", opened.append)
    args = argparse.Namespace(limit=25, daily_cap=25, delay=0, channel="web", dry_run=False, auto=True,
                              no_followup=True, followup_delay=0, max_age_days=14)
    assert wa_confirm.cmd_send(args) == 0
    assert opened == [] and not (tmp_path / "s.json").exists()
    assert "tidak ada loker 14 hari terakhir" in capsys.readouterr().out


def test_build_queue_leaves_out_vacancies_in_the_skip_list():
    # 2026-10-23: 75 vacancies were posted only to meet the quota; their
    # employers must not get a confirmation message.
    rows = [_row(job_id="1", company_name="Kuota", phone_raw="0811 1111 1111", title="Kasir",
                 source_url="https://www.instagram.com/p/Dd8Dt0pTch-/"),
            _row(job_id="2", company_name="Biasa", phone_raw="0812 2222 2222", title="Admin",
                 source_url="https://www.instagram.com/p/Dd8Dt0pTch-/")]
    skip = {wa_confirm.skip_key("https://www.instagram.com/p/Dd8Dt0pTch-/", " kasir ")}
    queue, skipped = build_queue(rows, max_age_days=0, skip=skip)
    assert [q["company_name"] for q in queue] == ["Biasa"]
    assert {s["job_id"]: s["why"] for s in skipped}["1"].startswith("dikecualikan")


# --- --channel playwright: what gets recorded, and when the run stops -------

class _FakeWa:
    """Stands in for wa_web.WhatsAppWeb; ``plan[phone]`` = results in order."""
    logged_in = True
    plan: dict = {}

    def __init__(self, profile, shots):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def login(self, wait_s, on_qr=None):
        return _FakeWa.logged_in

    def send(self, phone, text):
        result = _FakeWa.plan[phone].pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def screenshot(self, name):
        pass


def _run_playwright(tmp_path, monkeypatch, plan, logged_in=True):
    from src import wa_web
    monkeypatch.setattr(wa_web, "WhatsAppWeb", _FakeWa)
    monkeypatch.setattr(wa_confirm.time, "sleep", lambda s: None)
    monkeypatch.setattr(wa_confirm, "SENT_PATH", tmp_path / "s.json")
    _FakeWa.logged_in, _FakeWa.plan = logged_in, plan
    todo = [{"phone": p, "company_name": "PT " + p, "titles": ["Kasir"], "job_ids": [1], "message": "Halo Kak"}
            for p in plan]
    args = argparse.Namespace(login_wait=0, until=None, delay=0, delay_max=0, no_followup=False)
    sent: list = []
    return wa_confirm._send_playwright(args, todo, sent), sent


def test_playwright_records_the_main_message_before_the_followup(tmp_path, monkeypatch):
    from src.wa_web import WaFailed
    rc, sent = _run_playwright(tmp_path, monkeypatch, {
        "6281": ["sent", "sent"],                       # main + follow-up
        "6282": ["not_on_whatsapp"],
        "6283": ["pending", WaFailed("follow-up stuck")],  # main left, follow-up did not
    })
    assert rc == 0
    assert [(s["phone"], s["channel"], s.get("followup")) for s in sent] == [
        ("6281", "playwright", True), ("6282", NOT_ON_WHATSAPP, None), ("6283", "playwright", False)]
    assert sent[0]["sent_at"].endswith("+07:00")        # WIB, whatever the machine's clock
    assert json.loads((tmp_path / "s.json").read_text(encoding="utf-8")) == sent


def test_playwright_stops_after_three_failures_in_a_row(tmp_path, monkeypatch, capsys):
    from src.wa_web import WaFailed
    plan = {p: [WaFailed("x")] for p in ("6281", "6282", "6283", "6284")}
    rc, sent = _run_playwright(tmp_path, monkeypatch, plan)
    assert rc == 3 and sent == [] and len(plan["6284"]) == 1    # the fourth chat was never opened
    assert "halt=3 kali gagal berturut-turut" in capsys.readouterr().out


def test_playwright_stops_at_once_when_whatsapp_logs_out_or_restricts(tmp_path, monkeypatch, capsys):
    from src.wa_web import WaHalt
    rc, sent = _run_playwright(tmp_path, monkeypatch, {"6281": [WaHalt("akun WhatsApp dibatasi")], "6282": ["sent"]})
    assert rc == 3 and sent == []
    assert "halt=akun WhatsApp dibatasi" in capsys.readouterr().out
    rc, sent = _run_playwright(tmp_path, monkeypatch, {"6281": ["sent"]}, logged_in=False)
    assert rc == 3 and sent == []


def test_wa_web_snippet_matches_the_rendered_bubble():
    from src.wa_web import snippet
    assert snippet(FOLLOWUP_TEXT) == "Sebagai catatan tambahan:"
    assert snippet("Halo Kak, perkenalkan saya Tim Portal dari portal.example\n\nKami") == "Halo Kak, perkenalkan saya Tim Portal da"


def test_playwright_dry_run_sends_nothing(tmp_path, monkeypatch, capsys):
    from src import wa_web
    monkeypatch.setattr(wa_web, "WhatsAppWeb", None)          # any use of the browser would fail
    fresh = build_queue([_row()], max_age_days=0)[0][0]
    monkeypatch.setattr(wa_confirm, "QUEUE_PATH", tmp_path / "q.json")
    monkeypatch.setattr(wa_confirm, "SENT_PATH", tmp_path / "s.json")
    monkeypatch.setattr(wa_confirm, "load_sent", lambda: [])   # its default path is bound at import
    (tmp_path / "q.json").write_text(json.dumps([fresh]), encoding="utf-8")
    args = argparse.Namespace(limit=25, daily_cap=25, delay=0, delay_max=0, channel="playwright", dry_run=True,
                              auto=True, no_followup=False, followup_delay=0, max_age_days=0, until=None, login_wait=0)
    assert wa_confirm.cmd_send(args) == 0
    assert not (tmp_path / "s.json").exists() and "web.whatsapp.com/send" in capsys.readouterr().out


def test_teswa_sends_the_first_queued_text_and_the_followup_to_your_own_number(tmp_path, monkeypatch):
    from src import wa_web
    got = []

    class Recording(_FakeWa):
        def send(self, phone, text):
            got.append((phone, text))
            return "sent"
    monkeypatch.setattr(wa_web, "WhatsAppWeb", Recording)
    monkeypatch.setattr(wa_confirm.time, "sleep", lambda s: None)
    queue = tmp_path / "q.json"
    queue.write_text(json.dumps([{"message": "Halo PT A"}]), encoding="utf-8")
    monkeypatch.setattr(wa_confirm, "QUEUE_PATH", queue)
    _FakeWa.logged_in = True
    assert wa_confirm.main(["test", "0813-9876-5432"]) == 0
    assert got == [("6281398765432", "Halo PT A"), ("6281398765432", wa_confirm.FOLLOWUP_TEXT)]
    assert wa_confirm.main(["test", "021555123"]) == 2          # not a mobile number
    _FakeWa.logged_in = False
    assert wa_confirm.main(["test", "081398765432"]) == 3       # logged out: nothing sent
    assert len(got) == 2


def test_a_vacancy_cleared_by_hand_is_queued_despite_the_island_spread():
    class Spread:
        def score(self, source_url, title, posted):
            return {"priority": 1.0, "quality": None, "safety": "ok", "safety_reasons": []}

        def phone_spread(self, phone):
            return "nomor sama dipakai loker di 2 pulau berbeda"

    row = _row()
    queue, skipped = build_queue([row], max_age_days=0, ranker=Spread())
    assert not queue and skipped[0]["why"].startswith("risiko penipuan (cek manual)")
    cleared = {wa_confirm.skip_key(row["source_url"], row["title"])}
    queue, skipped = build_queue([row], max_age_days=0, ranker=Spread(), allow=cleared)
    assert len(queue) == 1 and not skipped


def test_whatsapps_not_registered_dialogs_are_recognised():
    from src.wa_web import INVALID
    assert INVALID.search("Nomor +62 883-123-540 tidak terdaftar di WhatsApp.")       # 2026-12-05
    assert INVALID.search("Phone number shared via url is invalid.")
    assert INVALID.search("The phone number +62 883 isn't on WhatsApp.")
    assert not INVALID.search("Pesan dan telepon terenkripsi secara end-to-end.")


def test_marketer_name_comes_from_env_file_then_default(tmp_path, monkeypatch):
    from src.wa_confirm import DEFAULT_MARKETER_NAME, marketer_name_from_env
    monkeypatch.delenv("PORTAL_MARKETER_NAME", raising=False)
    env = tmp_path / ".env"
    assert marketer_name_from_env(env) == DEFAULT_MARKETER_NAME
    env.write_text("PORTAL_MARKETER_NAME=Sari\n", encoding="utf-8")
    assert marketer_name_from_env(env) == "Sari"
    monkeypatch.setenv("PORTAL_MARKETER_NAME", "Budi")
    assert marketer_name_from_env(env) == "Budi"
