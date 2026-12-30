"""An age on a flyer is not years of experience (regression, 2026-09-07)."""

from src.cleaning.fields import extract_experience


def test_min_age_is_not_experience():
    assert extract_experience("Pria/Wanita, min. 18 thn / Min. SMA/SMK Sederajat") is None


def test_max_age_before_an_experience_bullet_is_ignored():
    text = "Pria, usia maksimal 35 tahun / Berpengalaman minimal 2 tahun sebagai Sales"
    assert extract_experience(text) == "Min. 2 tahun"


def test_age_range_then_fresh_graduate():
    assert extract_experience("Usia 18-30 tahun / Fresh Graduate welcome") == "Fresh Graduate"


def test_plain_experience_forms_still_work():
    assert extract_experience("Pengalaman min. 2 tahun di bidang yang sama") == "Min. 2 tahun"
    assert extract_experience("Minimal 1-3 tahun pengalaman") == "Min. 1-3 tahun"
    assert extract_experience("Min. 3 tahun berpengalaman di leasing") == "Min. 3 tahun"
    assert extract_experience("Diutamakan berpengalaman di bidang serupa") == "Berpengalaman di bidang serupa"
