#!/usr/bin/env python3
"""
Score the cleaning stage against a hand-labelled gold set.

    python scripts/eval_extraction.py --gold eval/gold-2026-09-06.json
    python scripts/eval_extraction.py --gold eval/gold-2026-09-06.json --no-llm
    python scripts/eval_extraction.py --gold eval/gold-2026-09-06.json --per-model [--only gemini]

--per-model scores every model of cleaning.llm (vision and text) on its own,
without the answer cache, and writes config/model_scores.json: score = mean
of title recall, title precision, company, phone and category (0-100). A
model scoring below cleaning.llm.min_score is not used by the clean. A model
that answered fewer than 90% of the posts (quota, errors) keeps its old score.

For every gold post the processed record is cleaned twice -- once with the
regex extractors only, once with the LLM extractor in front of them -- and
the rows are compared with what a human read off the flyer image:

  title recall     gold roles that some row names
  title precision  rows that name a gold role (the rest are junk rows)
  company          employer right (regex on the predicted name)
  phone            primary number equals the one on the flyer
  category         matched rows whose category is in the accepted set
  tugas/syarat     each item of the gold "rincian" (duties and requirements read
                   off the post) found in the column it belongs to; "salah kolom"
                   = found in another column (a requirement under duties, ...)
  clean            rows the stage would hand to data entry as-is

This is the honest answer to "is extraction >90% right now?": measured on
real posts, per field, with the failures printed so they can be fixed
rather than averaged away. The LLM answers are cached under data/llm/, so
re-running costs no quota.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.cleaning.cleaner import clean_payload  # noqa: E402
from src.cleaning.main import build_llm, build_resources, cleaning_settings  # noqa: E402
from src.utils.text import alpha_only  # noqa: E402


def load_records(date: str) -> dict[str, tuple[str, dict]]:
    out: dict[str, tuple[str, dict]] = {}
    for path in sorted((ROOT / "data" / "processed" / date).glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        for record in payload.get("records", []):
            url = record.get("post_url")
            if url:
                out[url] = (payload.get("province") or path.stem, record)
    return out


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


#: gold "di" names -> CleanRecord attributes searched for a rincian item.
RINCIAN_FIELDS = {"tugas": "tugas", "persyaratan": "persyaratan", "info": "informasi_tambahan",
                  "domisili": "domisili", "berkas": "berkas"}


def score_rincian(row, items: list[dict]) -> tuple[dict, list[str]]:
    """Each item: ok (in an accepted column), salah (only in another column) or hilang."""
    lines = {}
    for name, attr in RINCIAN_FIELDS.items():
        v = getattr(row, attr, None)
        lines[name] = [norm(x) for x in (v if isinstance(v, list) else [v] if v else [])]
    out, misses = {"ok": 0, "salah": 0, "hilang": 0}, []
    for it in items:
        where = {f for f, ls in lines.items() if any(re.search(it["pola"], x) for x in ls)}
        k = "ok" if where & set(it["di"].split("/")) else "salah" if where else "hilang"
        out[k] += 1
        if k != "ok":
            misses.append(f"{k} [{it['di']}] {it['teks']}" + (f" -> di {'/'.join(sorted(where))}" if where else ""))
    return out, misses


def score_post(gold: dict, rows: list) -> dict:
    titles = gold["titles"]
    matched_rows = [None] * len(rows)
    found = [False] * len(titles)
    for i, row in enumerate(rows):
        t = norm(row.judul_pekerjaan)
        for j, spec in enumerate(titles):
            if re.search(spec["pattern"], t):
                matched_rows[i] = j
                found[j] = True
                break
    cat_ok = cat_total = 0
    for i, row in enumerate(rows):
        j = matched_rows[i]
        if j is None or not titles[j].get("categories"):
            continue
        cat_total += 1
        cat_ok += row.kategori in titles[j]["categories"]
    company_pred = rows[0].perusahaan if rows else None
    if gold.get("company") is None:
        company_ok = not company_pred
    elif gold.get("company_optional") and not company_pred:
        company_ok = True
    else:
        company_ok = bool(company_pred) and bool(re.search(gold["company"], norm(company_pred)))
    phone_pred = rows[0].no_telepon if rows else None
    rin, rin_misses = {"ok": 0, "salah": 0, "hilang": 0}, []
    for i, row in enumerate(rows):
        j = matched_rows[i]
        if j is not None and titles[j].get("rincian"):
            r, m = score_rincian(row, titles[j]["rincian"])
            rin = {k: rin[k] + r[k] for k in rin}
            rin_misses += [f"{row.judul_pekerjaan[:30]}: {x}" for x in m]
    return {
        "rin_ok": rin["ok"], "rin_salah": rin["salah"], "rin_hilang": rin["hilang"], "rin_misses": rin_misses,
        "title_found": sum(found), "title_total": len(titles),
        "rows_ok": sum(1 for m in matched_rows if m is not None), "rows_total": len(rows),
        "company_ok": company_ok, "company_pred": company_pred,
        "phone_ok": phone_pred == gold["phone"], "phone_pred": phone_pred,
        "cat_ok": cat_ok, "cat_total": cat_total,
        "clean": sum(1 for r in rows if r.status == "clean"),
        "titles_pred": [r.judul_pekerjaan for r in rows],
        "cats_pred": [r.kategori for r in rows],
    }


def run(label: str, gold_posts: list[dict], records: dict, resources, llm, today) -> dict:
    totals = {k: 0 for k in ("title_found", "title_total", "rows_ok", "rows_total", "company_ok", "phone_ok",
                              "cat_ok", "cat_total", "clean", "posts", "posts_all_ok",
                              "rin_ok", "rin_salah", "rin_hilang")}
    print(f"\n=== {label} ===")
    for gold in gold_posts:
        hit = records.get(gold["post_url"])
        if not hit:
            print(f"  ?? {gold['post_url']} not in processed data")
            continue
        province, record = hit
        result = clean_payload({"province": province, "records": [record]}, "eval", resources,
                               today=today, llm=llm, require_phone=True)
        s = score_post(gold, result.debug)
        for k in ("title_found", "title_total", "rows_ok", "rows_total", "cat_ok", "cat_total", "clean",
                  "rin_ok", "rin_salah", "rin_hilang"):
            totals[k] += s[k]
        totals["company_ok"] += s["company_ok"]
        totals["phone_ok"] += s["phone_ok"]
        totals["posts"] += 1
        all_ok = (s["title_found"] == s["title_total"] and s["rows_ok"] == s["rows_total"]
                  and s["company_ok"] and s["phone_ok"] and s["cat_ok"] == s["cat_total"])
        totals["posts_all_ok"] += all_ok
        flag = "OK " if all_ok else "!! "
        print(f"  {flag}{gold['post_url'][-13:-1]:<12} titles {s['title_found']}/{s['title_total']} rows-ok {s['rows_ok']}/{s['rows_total']} "
              f"company={'ok' if s['company_ok'] else 'X:' + str(s['company_pred'])} "
              f"phone={'ok' if s['phone_ok'] else 'X:' + str(s['phone_pred'])} cat {s['cat_ok']}/{s['cat_total']} clean {s['clean']}"
              + ("" if all_ok else f"\n       pred: {list(zip(s['titles_pred'], s['cats_pred']))}")
              + "".join(f"\n       {m}" for m in s["rin_misses"]))
    return totals


def score_of(t: dict) -> float:
    parts = [(t["title_found"], t["title_total"]), (t["rows_ok"], t["rows_total"]), (t["company_ok"], t["posts"]),
             (t["phone_ok"], t["posts"]), (t["cat_ok"], t["cat_total"])]
    vals = [100.0 * a / b for a, b in parts if b]
    return round(sum(vals) / len(vals), 1) if vals else 0.0


def per_model(gold_path: str, gold: dict, records: dict, resources, today, config_dir: Path, only: str | None) -> int:
    llm_cfg = cleaning_settings(config_dir).get("llm") or {}
    specs = [(m, True) for m in (llm_cfg.get("vision") or {}).get("models") or []]
    specs += [(m, False) for m in llm_cfg.get("models") or []]
    out_path = config_dir / "model_scores.json"
    try:
        saved = json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    scores = saved.setdefault("scores", {})
    saved["about"] = ("score = mean of title recall, title precision, company, phone, category on the gold set "
                      "(scripts/eval_extraction.py --per-model); below cleaning.llm.min_score a model is not used")
    for model, is_vision in specs:
        if only and only not in model:
            continue
        ex = build_llm(config_dir, resources, True, vision=is_vision, scored=False)
        if ex is None or model not in (ex.vision_models if is_vision else ex.models):
            print(f"\n=== {model}: tidak ada API key, dilewati ===")
            continue
        ex.cache_dir, ex.confirm_numbers, ex.workers = None, False, 1
        if is_vision:
            ex.vision_models, ex.models = [model], []
        else:
            ex.models = [model]
        t = run(f"{model} ({'gambar' if is_vision else 'teks'})", gold["posts"], records, resources, ex, today)
        answered = ex.stats["vision_calls"] if is_vision else ex.stats["calls"]
        key = f"{'vision' if is_vision else 'text'}:{model}"
        row = {"score": score_of(t), "answered": answered,
               "posts": t["posts"], "measured": _dt.date.today().isoformat(), "gold": Path(gold_path).name,
               "fully_correct": t["posts_all_ok"], "rincian": rincian_pct(t)}
        if answered < 0.9 * t["posts"]:
            print(f"  -> {model}: hanya menjawab {answered}/{t['posts']} (kuota/eror), skor lama dipertahankan")
            row["score"] = (scores.get(key) or {}).get("score")
            row["note"] = f"pengukuran {row['measured']} hanya menjawab {answered}/{t['posts']}"
        scores[key] = row
        print(f"  -> {model}: skor {row['score']} (dijawab {answered}/{t['posts']}, benar penuh {t['posts_all_ok']}, "
              f"tugas/syarat {rincian_pct(t)}% salah kolom {t['rin_salah']} hilang {t['rin_hilang']})")
        out_path.write_text(json.dumps(saved, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"\n{out_path}")
    for m, r in sorted(scores.items(), key=lambda kv: -(kv[1].get("score") or 0)):
        print(f"  {str(r.get('score')):>6}  {m}")
    return 0


def rincian_pct(t: dict) -> float | None:
    """Share of gold duty/requirement items found in the right column (0-100)."""
    n = t["rin_ok"] + t["rin_salah"] + t["rin_hilang"]
    return round(100.0 * t["rin_ok"] / n, 1) if n else None


def pct(a: int, b: int) -> str:
    return f"{100.0 * a / b:5.1f}%" if b else "  n/a"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gold", required=True)
    ap.add_argument("--no-llm", action="store_true", help="regex path only")
    ap.add_argument("--vision", dest="vision", action="store_true", default=None,
                    help="also score the vision path (flyer image to a multimodal model); default: settings")
    ap.add_argument("--no-vision", dest="vision", action="store_false")
    ap.add_argument("--per-model", action="store_true", help="score each model alone; write config/model_scores.json")
    ap.add_argument("--only", default=None, help="with --per-model: only models whose name contains this")
    ap.add_argument("--today", default=None, help="YYYY-MM-DD used for deadline checks (default: gold date + 1)")
    args = ap.parse_args(argv)

    gold = json.loads(Path(args.gold).read_text(encoding="utf-8"))
    date = gold["date"]
    today = _dt.date.fromisoformat(args.today) if args.today else _dt.date.fromisoformat(date) + _dt.timedelta(days=1)
    records = load_records(date)
    config_dir = ROOT / "config"
    resources = build_resources(config_dir)
    settings = cleaning_settings(config_dir)
    if args.per_model:
        return per_model(args.gold, gold, records, resources, today, config_dir, args.only)

    runs = [("regex", None)]
    llm = None if args.no_llm else build_llm(config_dir, resources, True, vision=False)
    if llm is not None:
        runs.append(("llm + regex fallback", llm))
    vision = None
    if llm is not None and args.vision is not False:
        vision = build_llm(config_dir, resources, True, vision=True if args.vision else None)
        if vision is not None and vision.vision_enabled:
            runs.append(("vision + llm + regex", vision))
        else:
            vision = None

    results = {label: run(label, gold["posts"], records, resources, extractor, today) for label, extractor in runs}

    print("\n" + "=" * 78)
    print(f"{'metric':<28}" + "".join(f"{label:>24}" for label in results))
    rows = [
        ("title recall", lambda t: pct(t["title_found"], t["title_total"])),
        ("title precision (no junk)", lambda t: pct(t["rows_ok"], t["rows_total"])),
        ("company", lambda t: pct(t["company_ok"], t["posts"])),
        ("phone", lambda t: pct(t["phone_ok"], t["posts"])),
        ("category", lambda t: pct(t["cat_ok"], t["cat_total"])),
        ("post fully correct", lambda t: pct(t["posts_all_ok"], t["posts"])),
        ("tugas/syarat benar kolom", lambda t: pct(t["rin_ok"], t["rin_ok"] + t["rin_salah"] + t["rin_hilang"])),
        ("  salah kolom / hilang", lambda t: f"{t['rin_salah']:>3} / {t['rin_hilang']:<3}"),
        ("rows marked clean", lambda t: f"{t['clean']:>3} / {t['rows_total']:<3}"),
    ]
    for name, fn in rows:
        print(f"{name:<28}" + "".join(f"{fn(t):>24}" for t in results.values()))
    if llm is not None:
        print("\n" + llm.summary())
    if vision is not None:
        print("vision: " + vision.summary())
    print(f"\n{results['regex']['posts']} gold posts from {date}; settings cleaning.llm.models = {settings.get('llm', {}).get('models')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
