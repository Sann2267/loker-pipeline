# cleaning

The library that turns a messy caption plus OCR text into proper vacancy fields. The `clean` command in [loker-search](../../README.md) runs on it, and `portal-autofill` borrows it to recognise location lines when tidying up live listings.

The parsing functions never touch the network. Only `LLMExtractor` calls a model, and only if you hand it one.

## Importing it

The package is called `src.cleaning`, so run from the `loker-search` folder or put that folder on your `PYTHONPATH`:

```bash
cd loker-search
.venv/bin/python -c "from src.cleaning.phone import normalize_phone; print(normalize_phone('+62 812-3456-7890'))"
# 081234567890
```

Heads up: `portal-autofill` calls its package `src` too. If you need both in one process, `portal-autofill/src/reclean.py` shows how.

## Cleaning one post

```python
from pathlib import Path
from src.cleaning.main import build_resources
from src.cleaning.cleaner import clean_payload
from src.cleaning.report import render_clean_txt

resources = build_resources(Path("config"))
record = {
    "post_id": "1",
    "post_url": "https://www.instagram.com/p/CONTOH/",
    "caption": "LOWONGAN KERJA\nPosisi: Admin Gudang\nPersyaratan:\n- Min. SMA/SMK\n"
               "Penempatan: Bandung\nWA 0812 3456 7890\nPaling lambat 15 Januari 2027",
    "image_ocr_text": "", "province": "Jawa Barat", "city": "Bandung",
    "published_at": "2026-12-28T03:00:00+00:00",
    "is_job_post": True, "job_confidence": 1.0, "image_urls": [],
}
result = clean_payload({"province": "Jawa Barat", "records": [record]}, "contoh.json", resources)

print(result.clean[0].judul_pekerjaan)   # Admin Gudang
print(render_clean_txt(result))
```

`result.clean` has the listings that are good to go, `result.review` the ones someone should look at. Want a model involved? Build one with `build_llm(Path("config"), resources, enabled=True)` and pass it as `llm=`.

## What you get

| Module | Function | What it's for |
| --- | --- | --- |
| `phone` | `normalize_phone(text)` | One mobile number as `08...`, or `None` |
| | `find_phones(*texts)` | Every number, no repeats |
| | `pick_phone(*texts)` | The main number plus the leftovers |
| `email` | `find_emails(*texts)`, `pick_email(*texts)` | Emails out of messy text |
| `pic` | `extract_pic_name(*texts)` | The contact person's name, if there is one |
| `dates_id` | `parse_first_date(text, reference)` | Dates written in Indonesian |
| | `resolve_deadline(texts, published)` | The deadline, and why it picked that one |
| `fields` | `extract_experience(*texts)` | Experience needed |
| | `format_domisili(province, city)` | Location, formatted |
| `title_filter` | `rejection_reason(title)` | Why some text is not a job title |
| `taxonomy` | `TaxonomyMatcher` | Matches a title to the portal's categories |
| `placement` | `PlacementMatcher` | Spots lines that name a work location |
| `vision` | `prepare_image(bytes)` | Shrinks an image for the vision model |
| `llm` | `LLMExtractor` | Calls the model, caches and validates the answer |
| `report` | `render_clean_txt`, `render_debug_json` | Writes the output |

```python
import datetime as dt
from src.cleaning.phone import find_phones, pick_phone
from src.cleaning.dates_id import parse_first_date
from src.cleaning.fields import extract_experience

find_phones("WA 0812 3456 7890 / 0857-1111-2222")   # ['081234567890', '085711112222']
pick_phone("WA 0812 3456 7890 / 0857-1111-2222")    # ('081234567890', ['085711112222'])
parse_first_date("paling lambat 15 Januari 2027", dt.date(2026, 12, 30))   # 2027-01-15
extract_experience("pengalaman min. 2 tahun")       # 'Min. 2 tahun'
```

## House rules

- A number or email from a model has to be in the source text. Otherwise it's dropped.
- Categories have to exist in `config/categories.json`.
- Can't find a field? It stays empty. No guessing.
- The library never changes anything in `data/processed/`.

Changed a rule? Run `make test` from `loker-search`.
