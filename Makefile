# Manual operation of the Instagram job pipeline, without the dashboard.
#
#   make scrape START=2026-09-03 END=2026-09-10      posts published in that window, all provinces
#   make clean DATE=2026-09-10                       clean one scrape day (flyer image -> Gemini/Z.ai, then Groq text)
#   make preview DATES="2026-09-09 2026-09-10"       what portal-autofill would post, pooled over days
#   make audit                                       strict audit of the last preview -> out/pickall.json (+ .tsv to skim)
#   make submit PICK=out/pickall.json LIMIT=30       post those rows to portal.example (needs PORTAL_* in portal-autofill/.env)
#   make wa-build SINCE=2026-09-10 / make wa-send    WhatsApp confirmations, one chat at a time
#   make weekly                                      scrape since the last batch, hand it to the autopilot server
#   make test                                        every test suite, no network
#
# Both projects use their own .venv (see README.md); override with PY_LS=... PY_KA=...
# Logs go to loker-search/data/logs/.

LS      := loker-search
KA      := portal-autofill
PY_LS   ?= $(CURDIR)/$(LS)/.venv/bin/python
PY_KA   ?= $(CURDIR)/$(KA)/venv/bin/python
LOGS    := $(LS)/data/logs

TODAY   = $(shell $(PY_LS) -c "import datetime;print(datetime.date.today().isoformat())")
START   ?= $(TODAY)
END     ?= $(TODAY)
DATE    ?= $(TODAY)
DATES   ?= $(DATE)
PROV    ?= all
LIMIT   ?= 30
DELAY   ?= 4
SINCE   ?= $(TODAY)

.PHONY: help weekly scrape scrape-province clean clean-text reocr preview posted audit submit wa-build wa-send wa-status test

help:
	@sed -n '3,11p' Makefile

## Laptop, weekly: scrape every province since the last batch, then upload it; the VPS does the rest.
weekly:
	PYTHON=$(PY_LS) bash autopilot/weekly.sh

# ---- loker-search ------------------------------------------------------------

## Scrape every province for posts published START..END (profile surface: 12 newest posts per account).
scrape:
	@mkdir -p $(LOGS)
	cd $(LS) && PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1 $(PY_LS) -m src scrape --province "$(PROV)" --start-date $(START) --end-date $(END) 2>&1 | tee data/logs/scrape-$(START)..$(END).log

## One province only, e.g. make scrape-province PROV="Jawa Barat" START=2026-09-10
scrape-province: scrape

## Clean a scrape day: LLM with the flyer image first (cleaning.llm.vision), text models as fallback, regex last.
clean:
	@mkdir -p $(LOGS)
	cd $(LS) && PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1 $(PY_LS) -m src clean --date $(DATE) 2>&1 | tee data/logs/clean-$(DATE).log

## Same, OCR text only (no image calls) -- for comparisons or when every vision quota is spent.
clean-text:
	cd $(LS) && PYTHONIOENCODING=utf-8 $(PY_LS) -m src clean --date $(DATE) --no-vision

## Re-read the cached flyer images with the current OCR settings (slow: ~3 s per image).
reocr:
	cd $(LS) && PYTHONIOENCODING=utf-8 $(PY_LS) -m src.ocr.reocr --date $(DATE)

# ---- portal-autofill ---------------------------------------------------------

## Dry run: map the cleaned days to portal's form, refresh what is already on the site, write out/preview-*.json.
preview:
	cd $(KA) && PYTHONIOENCODING=utf-8 $(PY_KA) -m src.main $(foreach d,$(DATES),--date $(d)) --refresh-posted

## Only refresh out/posted-on-site.json from the marketer list.
posted:
	cd $(KA) && PYTHONIOENCODING=utf-8 $(PY_KA) -m src.existing

## Strict audit of the newest preview; writes out/pickall.json (every deployable row) and out/pickall.tsv to skim.
audit:
	cd $(KA) && PYTHONIOENCODING=utf-8 $(PY_KA) scripts/strict_audit.py "$$(ls -t out/preview-*.json | head -1)" --pick 2000 --out out/pickall.json

## Post rows from PICK (a JSON list of {source_url, title}) -- at most LIMIT, DELAY seconds apart. Already-submitted rows are skipped.
submit:
	@test -n "$(PICK)" || (echo "usage: make submit PICK=out/pickall.json LIMIT=30 DATES=\"...\"" && exit 2)
	cd $(KA) && PYTHONIOENCODING=utf-8 $(PY_KA) -m src.main $(foreach d,$(DATES),--date $(d)) --pick $(PICK) --limit $(LIMIT) --delay $(DELAY) --submit

# ---- WhatsApp confirmations (by hand, one chat at a time) --------------------

## Build out/wa-queue.json from vacancies entered since SINCE that still wait for review.
wa-build:
	cd $(KA) && PYTHONIOENCODING=utf-8 $(PY_KA) -m src.wa_confirm build --since $(SINCE)

## Open the queued chats one by one with the text typed; you press Send. 30 a day, 45 s apart.
wa-send:
	cd $(KA) && PYTHONIOENCODING=utf-8 $(PY_KA) -m src.wa_confirm send --limit $(LIMIT) --delay 45

wa-status:
	cd $(KA) && $(PY_KA) -m src.wa_confirm status

# ---- misc ----------------------------------------------------------------------

test:
	cd $(LS) && $(PY_LS) -m pytest -q tests
	cd $(KA) && $(PY_KA) -m pytest -q tests
	cd autopilot && $(PY_LS) -m pytest -q
	cd loker-account-search && $(PY_LS) -m pytest -q tests
