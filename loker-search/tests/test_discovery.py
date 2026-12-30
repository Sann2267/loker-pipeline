"""Account discovery: candidate generation, scoring, and the template budget cap."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.scraper.discovery import AccountDiscovery


@pytest.fixture()
def discovery(cfg):
    return AccountDiscovery(cfg, fetcher=MagicMock(), stats=MagicMock())


class TestCandidateUsernames:
    def test_generates_from_province_and_every_city(self, discovery):
        candidates = discovery.candidate_usernames("Bali")
        assert "lokerbali" in candidates
        assert "lokerdenpasar" in candidates

    def test_no_duplicates(self, discovery):
        candidates = discovery.candidate_usernames("Bali")
        assert len(candidates) == len(set(candidates))

    def test_includes_short_colloquial_aliases(self, project_root):
        """Regression: official-name-only generation missed 'jogja'-style
        accounts entirely for DI Yogyakarta — verified live (only 1/50 hit vs.
        the province's actual well-known nickname never being tried)."""
        from src.config import load_config

        cfg = load_config(project_root / "config" / "settings.yaml",
                          {"scraper": {"provinces": ["DI Yogyakarta"]}})
        d = AccountDiscovery(cfg, fetcher=MagicMock(), stats=MagicMock())
        candidates = d.candidate_usernames("DI Yogyakarta")
        assert "lokerjogja" in candidates

    def test_long_descriptive_aliases_are_skipped(self, project_root):
        """'kota bandung' must not duplicate the 'bandung' slug with extra requests."""
        from src.config import load_config

        cfg = load_config(project_root / "config" / "settings.yaml",
                          {"scraper": {"provinces": ["Jawa Barat"]}})
        d = AccountDiscovery(cfg, fetcher=MagicMock(), stats=MagicMock())
        slugs = d._slugs_for_province("Jawa Barat")
        assert "kotabandung" not in slugs


class TestScoring:
    def test_job_plus_geo_signal_scores_highest(self, discovery):
        score = discovery.score_candidate("Bali", "infolokerbali", "Info Loker Bali")
        assert score >= 2.0

    def test_job_signal_alone_is_not_enough(self, discovery):
        """A generic national job board must not qualify for every province."""
        score = discovery.score_candidate("Bali", "lokerindonesia", "Loker Indonesia")
        assert score < 2.0

    def test_geo_signal_alone_is_not_enough(self, discovery):
        score = discovery.score_candidate("Bali", "wisatabali", "Wisata Bali")
        assert score < 2.0

    def test_short_abbreviation_does_not_false_positive(self, discovery):
        """4-char minimum on city aliases: 'bdg' must not match inside random text."""
        score = discovery.score_candidate("Jawa Barat", "abdgabc", "")
        assert score < 1.5


class TestTemplateBudgetCap:
    def test_stops_after_max_candidates_tried(self, discovery, monkeypatch):
        """Regression: an unbounded scan over every place x pattern combination
        could cost hundreds of requests on a province with a low hit rate."""
        monkeypatch.setattr(discovery, "verify", lambda *a, **kw: None)
        discovery.discovery_cfg = {**discovery.discovery_cfg, "max_candidates_tried": 5}

        calls = {"n": 0}
        original_verify = discovery.verify

        def counting_verify(*a, **kw):
            calls["n"] += 1
            return original_verify(*a, **kw)

        monkeypatch.setattr(discovery, "verify", counting_verify)
        found: dict = {}
        discovery._templates("Bali", found, limit=10)
        assert calls["n"] == 5
        assert found == {}

    def test_zero_cap_means_unbounded(self, discovery, monkeypatch):
        monkeypatch.setattr(discovery, "verify", lambda *a, **kw: None)
        discovery.discovery_cfg = {**discovery.discovery_cfg, "max_candidates_tried": 0}
        calls = {"n": 0}

        def counting_verify(*a, **kw):
            calls["n"] += 1
            return None

        monkeypatch.setattr(discovery, "verify", counting_verify)
        found: dict = {}
        discovery._templates("Bali", found, limit=10)
        assert calls["n"] == len(discovery.candidate_usernames("Bali"))

    def test_stops_early_once_limit_reached(self, discovery, monkeypatch):
        """A cheap safety net: hitting the account limit stops the scan too,
        independent of the candidate budget."""
        from src.scraper.discovery import Account

        calls = {"n": 0}

        def fake_verify(username, province, origin="template"):
            calls["n"] += 1
            return Account(username=username, province=province, user_id="1",
                           origin=origin, score=3.0)

        monkeypatch.setattr(discovery, "verify", fake_verify)
        found: dict = {}
        discovery._templates("Bali", found, limit=2)
        assert len(found) == 2
        assert calls["n"] == 2
