# loker-search

This is the app that collects public job posts from Instagram, reads the flyers, and turns them into listings you can drop into a form. For the big picture, see the [main README](../README.md).

```text
accounts → posts → date filter → classify → OCR → store → clean
```

## Running it on its own

```bash
cd loker-search
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
cp .env.example .env

.venv/bin/python -m src verify-config --province "Jawa Barat"   # sanity check, no network
.venv/bin/python -m src scrape --province "Jawa Barat" --start-date 2026-12-01 --end-date 2026-12-07
.venv/bin/python -m src clean --date 2026-12-07
```

Dates are always absolute, never "last 7 days". Not sure which date to clean? Check the folder names in `data/processed/`.

## Environment variables

These go in `.env`. Only the `clean` step needs them; scraping and OCR work without any keys.

| Variable | Used for |
| --- | --- |
| `GROQ_API_KEY` | Text models |
| `GEMINI_API_KEY` | Main vision models |
| `ZAI_API_KEY` | Backup vision model |
| `OPENROUTER_API_KEY` | Last resort, text and vision |

No key for a model? It gets skipped. No keys at all? `clean` falls back to regex. Everything else lives in `config/settings.yaml`, and you can override it with `IGJOBS_` variables or CLI flags.

## Commands

| Command | What it does |
| --- | --- |
| `make scrape PROVINCE="Bali"` | One province |
| `make scrape-all START_DATE=... END_DATE=...` | Every province, one process each |
| `make discover PROVINCE="Bali"` | Adds accounts to `config/accounts.json` |
| `python -m src clean --date ... --no-vision` | Text models only |
| `python -m src clean --date ... --no-llm` | Regex only, no network |
| `make checkpoint` | Which provinces are done |
| `make stats` | Database summary |
| `make test`, `make test-scrape-all` | Tests, no network |

Something acting up? You can poke at each stage separately:

```bash
.venv/bin/python -m src.scraper.main --account ACCOUNT_NAME --max-pages 2
.venv/bin/python -m src.extraction.main --text "LOWONGAN KERJA Admin Gudang ..."
.venv/bin/python -m src.ocr.main --image flyer.jpg --show-boxes
```

## Endpoints it reads

The app doesn't expose an API of its own. Every Instagram URL it touches lives in `src/scraper/endpoints.py`, so when Instagram changes something there's one file to fix.

| Source | Last known status | Role |
| --- | --- | --- |
| Public profile page | Readable without login | Main route, 12 newest posts per account |
| Post page | Readable without login | Full caption and images |
| `feed/user` | Behind a login since September 2026 | Can't rely on it anymore |
| Keyword and hashtag search | Always behind a login | Not used, discovery goes by account |

The main route only shows the 12 newest posts, so scrape regularly; weekly works fine. Super active accounts can still slip a few posts past you.

## Exit codes

`scrape_all.sh` uses these to decide what to do next.

| Code | Meaning | What happens |
| --- | --- | --- |
| 0 | All good | On to the next province |
| 1 | Crashed | One more try |
| 2 | Bad config or rejected session | Stop everything |
| 3 | Instagram changed its data format | Stop everything |
| 4 | Throttled by Instagram | Park it, then resume from the checkpoint later |

## Where stuff ends up

```text
data/raw/<date>/                       original responses
data/processed/<date>/<Province>.json  one record per post
data/clean/<date>/<Province>/
    clean.txt     ready to enter
    review.txt    something's missing, needs a human
    debug.json    every field; this is what portal-autofill reads
data/database/instagram_jobs.db        SQLite plus the dedup index
```

`data/` never goes into git. Listings without a mobile number land in `review.txt` unless you pass `--allow-no-phone`.

## Code layout

| Folder | What's inside |
| --- | --- |
| `src/scraper/` | Account discovery, fetching, pagination |
| `src/extraction/` | Job classifier, location, contacts, dates |
| `src/ocr/` | RapidOCR or Tesseract, column-aware reading order |
| `src/cleaning/` | [The cleaning library](src/cleaning/README.md) |
| `src/storage/` | JSON, CSV, SQLite, checkpoints |
| `config/` | Settings, accounts, locations, categories, model scores |

## Measuring accuracy

```bash
.venv/bin/python scripts/eval_extraction.py --gold eval/gold-NAME.json --per-model
```

The labelled set isn't included because it has real contact details in it. Make your own from posts you've read yourself; the top of `scripts/eval_extraction.py` explains what gets scored.

## When things go wrong

| What you see | What to check |
| --- | --- |
| OCR fails on every image | Is `onnxruntime` installed? `rapidocr` doesn't pull it in for you |
| Lots of provinces exit with 4 | Your IP is throttled. Give it about two hours and go again |
| "BUDGET HABIS" in the log | Daily model quota is used up; `scripts/clean_all.sh DATE` waits for the reset |
| Lots of "fallback teks" | The vision model isn't answering; run `clean` again once the quota is back |
