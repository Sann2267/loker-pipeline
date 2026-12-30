"""wa_rank: the WhatsApp queue order (freshness + completeness + safety)."""
from __future__ import annotations

import datetime as _dt

from src import wa_confirm
from src.wa_rank import freshness_points, safety


def test_a_real_fee_demand_is_risky():
    lv, why, _ = safety("Biaya pendaftaran: Rp650.000 + formulir Rp50.000. Hubungi 0853...")
    assert lv == "risky" and "minta biaya" in why[0]


def test_anti_scam_warnings_are_not_risky():
    # Seen on 2026-11-03 in hundreds of real captions: warnings, not demands.
    for text in ("Hindari untuk lakukan transfer uang dengan alasan apapun.",
                 "Laporkan jika menemukan lowongan yang meminta biaya administrasi Rp100.000.",
                 "Seluruh proses rekrutmen gratis dan tidak dipungut biaya apapun."):
        assert safety(text)[0] == "ok", text


def test_no_fee_statement_and_company_mail_are_a_bonus():
    assert safety("Pendaftaran gratis, tidak dipungut biaya.")[2] is True
    assert safety("Kirim CV", email="hr@majujaya.co.id")[2] is True
    assert safety("Kirim CV", email="majujaya@gmail.com")[2] is False


def test_part_time_extra_income_is_not_mlm_but_capital_pitch_is():
    assert safety("Part time untuk kamu yang ingin penghasilan tambahan. Crew outlet.")[0] == "ok"
    lv, why, _ = safety("Nggak perlu nunggu modal kumpul buat mulai cari penghasilan tambahan, jadi mitra.")
    assert lv == "check" and why == ["gaya MLM / modal"]


def test_freshness_points():
    today = _dt.date(2026, 11, 3)
    assert freshness_points("2026-11-03", today) == 50
    assert freshness_points("2026-10-20", today) == 0          # 14 days old
    assert freshness_points(None, today) == 0


class _FakeRanker:
    def __init__(self, table):
        self.table = table

    def score(self, source_url, title, posted):
        return self.table[title]


def _row(**kw):
    base = dict(no=1, job_id="1", title="Kasir", company_name="Toko", location="Medan", entered="2026-11-01",
                phone_raw="0811 1111 1111", status_code="PENDING", preview_url="https://portal.example/p",
                source_url="https://www.instagram.com/p/Dd8Dt0pTch-/", login_email="", login_pass="")
    base.update(kw)
    return base


def test_queue_follows_priority_and_leaves_out_risky_posts():
    rows = [_row(job_id="1", title="Lama Lengkap", company_name="A", phone_raw="0811 1111 1111"),
            _row(job_id="2", title="Baru Tipis", company_name="B", phone_raw="0812 2222 2222"),
            _row(job_id="3", title="Penipuan", company_name="C", phone_raw="0813 6622 7437"),
            _row(job_id="4", title="MLM", company_name="D", phone_raw="0814 4045 3102")]
    ranker = _FakeRanker({
        "Lama Lengkap": {"priority": 70.0, "quality": 19, "safety": "ok", "safety_reasons": []},
        "Baru Tipis": {"priority": 55.0, "quality": 5, "safety": "ok", "safety_reasons": []},
        "Penipuan": {"priority": 99.0, "quality": 19, "safety": "risky", "safety_reasons": ["minta biaya"]},
        "MLM": {"priority": 20.0, "quality": 10, "safety": "check", "safety_reasons": ["gaya MLM / modal"]},
    })
    queue, skipped = wa_confirm.build_queue(rows, max_age_days=0, ranker=ranker)
    assert [q["company_name"] for q in queue] == ["A", "B", "D"]
    assert queue[2]["safety"] == "check"
    assert {s["job_id"]: s["why"] for s in skipped}["3"].startswith("risiko penipuan")


def test_one_number_recruiting_on_two_islands_is_flagged(tmp_path):
    import datetime as dt
    import json
    from src.wa_rank import Ranker
    day = tmp_path / "2026-11-10"
    day.mkdir()
    recs = [
        {"post_url": "https://www.instagram.com/p/AAA/", "province": "Kalimantan Barat", "city": "Pontianak",
         "caption": "Admin Pelayanan. Wa : 0823 13070099"},
        {"post_url": "https://www.instagram.com/p/BBB/", "province": "Sulawesi Utara", "city": "Manado",
         "caption": "Admin Online (WFH). WhatsApp: 0823 1307 0099"},
        {"post_url": "https://www.instagram.com/p/CCC/", "province": "Jawa Tengah", "city": "Semarang",
         "caption": "Kasir. WA 0812 9876 5432"},
        {"post_url": "https://www.instagram.com/p/DDD/", "province": "DI Yogyakarta", "city": "Sleman",
         "caption": "Kasir cabang Sleman. WA 0812-9876-5432"},
    ]
    (day / "x.json").write_text(json.dumps({"records": recs}))
    r = Ranker(today=dt.date(2026, 11, 13), out_dir=tmp_path, processed_root=tmp_path)
    why = r.phone_spread("6282313070099")
    assert why and "2 pulau" in why and "Pontianak" in why and "Manado" in why
    assert r.phone_spread("6281298765432") is None      # Jateng + DIY: one island group
    assert r.phone_spread("6281111111111") is None
