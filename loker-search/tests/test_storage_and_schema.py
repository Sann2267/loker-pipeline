"""Output-schema validation, storage round-trips, config loading, checkpoints."""

from __future__ import annotations

import csv
import json

import pytest
from pydantic import ValidationError

from src.config import ConfigError, load_config
from src.models.job_post import OUTPUT_FIELDS, JobPost
from src.storage.checkpoint import Checkpoint
from src.storage.csv_writer import CSVWriter
from src.storage.json_writer import JSONLWriter, ProcessedJSONWriter, RawWriter
from src.storage.sqlite import SQLiteStore


def make_post(**kw) -> JobPost:
    base = dict(
        post_id="3960670621112523552",
        post_url="https://www.instagram.com/p/Db3IPIDvNsg/",
        account_username="infolokerbandung",
        published_at="2026-08-10T13:32:35Z",
        scraped_at="2026-08-11T00:00:00Z",
        province="Jawa Barat",
        city="Cimahi",
        is_job_post=True,
        job_confidence=0.93,
        caption="WE ARE HIRING — CREATIVE",
        hashtags=["WeAreHiring", "LokerCimahi"],
        image_urls=["https://cdn.example/a.webp"],
    )
    base.update(kw)
    return JobPost(**base)


class TestSchema:
    def test_every_required_field_exists(self):
        required = {
            "post_id", "post_url", "account_username", "account_display_name",
            "published_at", "scraped_at", "province", "city", "is_job_post",
            "job_confidence", "job_title", "company_name", "employment_type",
            "salary", "description", "requirements", "application_method",
            "contact_information", "caption", "hashtags", "image_urls",
            "image_ocr_text", "source", "scraper_version",
        }
        assert required <= set(OUTPUT_FIELDS)

    def test_unset_fields_are_null_not_empty_string(self):
        post = JobPost()
        for name in ("job_title", "company_name", "salary", "requirements",
                     "application_method", "image_ocr_text", "province", "city"):
            assert getattr(post, name) is None

    def test_empty_string_becomes_null(self):
        assert JobPost(job_title="", salary="   ").job_title is None

    def test_list_fields_default_to_empty_lists(self):
        post = JobPost()
        assert post.hashtags == [] and post.image_urls == []

    def test_confidence_is_clamped(self):
        assert make_post(job_confidence=5.0).job_confidence == 1.0
        assert make_post(job_confidence=-1.0).job_confidence == 0.0

    def test_unknown_field_is_rejected(self):
        with pytest.raises(ValidationError):
            JobPost(not_a_real_field="x")

    def test_to_row_flattens_for_tabular_output(self):
        row = make_post(contact_information={"emails": ["a@b.com"]}).to_row()
        assert row["hashtags"] == "WeAreHiring | LokerCimahi"
        assert json.loads(row["contact_information"])["emails"] == ["a@b.com"]

    def test_json_round_trip(self):
        post = make_post()
        assert JobPost(**json.loads(json.dumps(post.model_dump()))) == post


class TestSQLite:
    def test_write_then_read(self, tmp_path):
        with SQLiteStore(tmp_path / "db.sqlite") as db:
            assert db.upsert_many([make_post()]) == 1
            assert db.count() == 1
            assert db.count("is_job_post = 1") == 1

    def test_upsert_is_idempotent(self, tmp_path):
        with SQLiteStore(tmp_path / "db.sqlite") as db:
            db.upsert_many([make_post()])
            db.upsert_many([make_post(job_confidence=0.99)])
            assert db.count() == 1

    def test_dedup_keys_enable_cross_run_detection(self, tmp_path):
        path = tmp_path / "db.sqlite"
        with SQLiteStore(path) as db:
            db.upsert_many([make_post()])
        with SQLiteStore(path) as db:
            assert db.has_key("id:3960670621112523552")
            assert db.has_key("url:https://www.instagram.com/p/Db3IPIDvNsg/")
            assert not db.has_key("id:does-not-exist")

    def test_by_province(self, tmp_path):
        with SQLiteStore(tmp_path / "db.sqlite") as db:
            db.upsert_many([
                make_post(),
                make_post(post_id="2", post_url="https://www.instagram.com/p/B/", province="Bali"),
                make_post(post_id="3", post_url="https://www.instagram.com/p/C/", province=None),
            ])
            counts = dict(db.by_province())
        assert counts["Jawa Barat"] == 1 and counts["Bali"] == 1 and counts["(undetected)"] == 1

    def test_record_without_post_id_still_stored(self, tmp_path):
        with SQLiteStore(tmp_path / "db.sqlite") as db:
            db.upsert_many([make_post(post_id=None)])
            assert db.count() == 1

    def test_schema_has_all_model_columns(self, tmp_path):
        with SQLiteStore(tmp_path / "db.sqlite") as db:
            cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(job_posts)")}
        assert set(OUTPUT_FIELDS) <= cols


class TestFileWriters:
    def test_jsonl_one_object_per_line(self, tmp_path):
        w = JSONLWriter(tmp_path / "jobs.jsonl")
        w.write_many([make_post(), make_post(post_id="2")])
        lines = (tmp_path / "jobs.jsonl").read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 2
        assert json.loads(lines[0])["post_id"] == "3960670621112523552"

    def test_csv_header_matches_the_model(self, tmp_path):
        CSVWriter(tmp_path / "jobs.csv").write_many([make_post()])
        with (tmp_path / "jobs.csv").open(encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        assert list(rows[0].keys()) == OUTPUT_FIELDS

    def test_csv_cells_contain_no_newlines(self, tmp_path):
        CSVWriter(tmp_path / "jobs.csv").write_many([make_post(caption="line one\nline two")])
        with (tmp_path / "jobs.csv").open(encoding="utf-8-sig") as fh:
            row = next(csv.DictReader(fh))
        assert "\n" not in row["caption"] and "⏎" in row["caption"]

    def test_csv_append_does_not_repeat_the_header(self, tmp_path):
        path = tmp_path / "jobs.csv"
        CSVWriter(path).write_many([make_post()])
        CSVWriter(path).write_many([make_post(post_id="2")])
        with path.open(encoding="utf-8-sig") as fh:
            assert len(list(csv.DictReader(fh))) == 2

    def test_raw_writer_preserves_the_payload_verbatim(self, tmp_path):
        payload = {"items": [{"pk": "1"}], "more_available": True}
        path = RawWriter(tmp_path / "raw").write_page("acc", 1, payload)
        assert json.loads(path.read_text(encoding="utf-8")) == payload

    def test_processed_writer_groups_by_province(self, tmp_path):
        path = ProcessedJSONWriter(tmp_path / "processed").write_province("Jawa Barat", [make_post()])
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["province"] == "Jawa Barat" and data["count"] == 1

    def test_processed_json_second_run_merges_instead_of_overwriting(self, tmp_path):
        # A resumed run only carries the accounts it had left; the first
        # run's records must survive it (2026-10-02: Aceh 48 -> 1).
        writer = ProcessedJSONWriter(tmp_path / "processed", run_date="2026-10-02")
        writer.write_province("Aceh", [make_post(post_id="1"), make_post(post_id="2", job_title="Lama")])
        path = writer.write_province("Aceh", [make_post(post_id="2", job_title="Baru"), make_post(post_id="3")])
        data = json.loads(path.read_text(encoding="utf-8"))
        assert [r["post_id"] for r in data["records"]] == ["1", "2", "3"]
        assert data["records"][1]["job_title"] == "Baru"
        assert data["count"] == 3 and data["job_posts"] == 3

    def test_disabled_writers_do_nothing(self, tmp_path):
        JSONLWriter(tmp_path / "x.jsonl", enabled=False).write_many([make_post()])
        assert not (tmp_path / "x.jsonl").exists()


class TestCheckpoint:
    def test_marks_and_recognises_completed_work(self, tmp_path):
        cp = Checkpoint(tmp_path / "cp.json")
        cp.load(Checkpoint.signature(["Jawa Barat"], "a", "b"))
        assert not cp.is_done("Jawa Barat", "acc")
        cp.mark_done("Jawa Barat", "acc")
        assert cp.is_done("Jawa Barat", "acc")

    def test_survives_a_restart(self, tmp_path):
        sig = Checkpoint.signature(["Jawa Barat"], "a", "b")
        first = Checkpoint(tmp_path / "cp.json")
        first.load(sig)
        first.mark_done("Jawa Barat", "acc")

        second = Checkpoint(tmp_path / "cp.json")
        assert second.load(sig) is True
        assert second.is_done("Jawa Barat", "acc")

    def test_different_parameters_invalidate_it(self, tmp_path):
        first = Checkpoint(tmp_path / "cp.json")
        first.load(Checkpoint.signature(["Jawa Barat"], "2026-08-07", "now"))
        first.mark_done("Jawa Barat", "acc")

        second = Checkpoint(tmp_path / "cp.json")
        assert second.load(Checkpoint.signature(["Bali"], "2026-08-07", "now")) is False
        assert not second.is_done("Jawa Barat", "acc")

    def test_clear(self, tmp_path):
        cp = Checkpoint(tmp_path / "cp.json")
        cp.load("sig")
        cp.mark_done("Jawa Barat", "acc")
        cp.clear()
        assert not cp.is_done("Jawa Barat", "acc")


class TestConfig:
    def test_loads_defaults(self, project_root):
        cfg = load_config(project_root / "config" / "settings.yaml")
        assert cfg.provinces and cfg.window.start < cfg.window.end

    def test_all_expands_to_38_provinces(self, project_root):
        cfg = load_config(project_root / "config" / "settings.yaml",
                          {"scraper": {"provinces": "all"}})
        assert len(cfg.provinces) == 38

    def test_cli_overrides_win(self, project_root):
        from src.utils.dates import to_local_iso

        cfg = load_config(project_root / "config" / "settings.yaml",
                          {"scraper": {"provinces": ["Bali"], "start_date": "2026-01-01"}})
        assert cfg.provinces == ["Bali"]
        # window.start is stored in UTC, so 2026-01-01 00:00 Jakarta is
        # 2025-12-31 17:00 UTC — assert on the LOCAL rendering, which is what
        # the operator actually typed.
        assert to_local_iso(cfg.window.start, cfg.timezone).startswith("2026-01-01T00:00:00")

    def test_unknown_province_raises_with_a_helpful_message(self, project_root):
        with pytest.raises(ConfigError, match="Unknown province"):
            load_config(project_root / "config" / "settings.yaml",
                        {"scraper": {"provinces": ["Atlantis"]}})

    def test_unknown_city_raises(self, project_root):
        with pytest.raises(ConfigError, match="Unknown city"):
            load_config(project_root / "config" / "settings.yaml",
                        {"scraper": {"provinces": ["Bali"], "cities": ["Bandung"]}})

    def test_bad_ocr_engine_raises(self, project_root):
        with pytest.raises(ConfigError, match="ocr.engine"):
            load_config(project_root / "config" / "settings.yaml", {"ocr": {"engine": "magic"}})

    def test_bad_confidence_raises(self, project_root):
        with pytest.raises(ConfigError, match="minimum_confidence"):
            load_config(project_root / "config" / "settings.yaml",
                        {"classification": {"minimum_confidence": 7}})

    def test_queries_combine_job_terms_with_places(self, cfg):
        queries = cfg.build_queries("Jawa Barat")
        assert any("bandung" in q.lower() for q in queries)
        assert any(q.lower().startswith("loker") for q in queries)
        assert len(queries) > 20

    def test_city_narrowing_shrinks_the_query_set(self, project_root):
        wide = load_config(project_root / "config" / "settings.yaml",
                           {"scraper": {"provinces": ["Jawa Barat"]}})
        narrow = load_config(project_root / "config" / "settings.yaml",
                             {"scraper": {"provinces": ["Jawa Barat"], "cities": ["Bandung"]}})
        assert len(narrow.build_queries("Jawa Barat")) < len(wide.build_queries("Jawa Barat"))
