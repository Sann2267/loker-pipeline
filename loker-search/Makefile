# loker-search — convenience wrapper around `python -m src.*`.
#
# Run `make help` for the target list. Every target is a thin wrapper around a
# command documented in README.md; nothing here is logic that isn't equally
# reachable by typing the underlying `python -m src...` command directly.
#
# ---- Why `scrape-all` runs provinces one at a time, not `--province all` ----
# A single `python -m src --province all` invocation is ONE process with ONE
# HTTP session. src/pipeline.py's circuit breaker trips after
# `consecutive_transient_failures_before_stop` accounts in a row time out, and
# when it trips it abandons EVERY remaining province in that run — not just the
# one it was on (see process_province()/run() in src/pipeline.py). `scrape-all`
# below instead launches one subprocess per province, so a block in province 12
# only costs province 12 while 13-38 run in fresh sessions.
#
# ---- Why blocked provinces are DEFERRED to the end, not retried in place ----
# Measured 2026-08-17 over a 3h52m real run: when Instagram throttles this IP it
# accepts the TCP connection and then sends nothing at all. All 172 timeouts that
# day landed between 30000ms and 30029ms — every single one burned the full
# ceiling, not one arrived late. Retrying immediately on the same IP therefore
# never worked; what DID work was time. The exact endpoints that failed all day
# returned HTTP 200 in 0.3-0.9s once ~2h had passed.
#
# So this Makefile does not sit in a retry loop against a throttled IP. A
# province whose run exits 4 (RUN INCOMPLETE — see src/main.py) is pushed onto a
# deferred queue and re-attempted only after every other province has been
# tried, which supplies the one thing that actually helps: elapsed time. Its
# uncrawled accounts were deliberately left off the checkpoint
# (src/storage/checkpoint.py), so the second pass resumes exactly where the
# first stopped rather than redoing finished work.

PYTHON  := .venv/bin/python
SHELL   := bash
.ONESHELL:
.SHELLFLAGS := -eu -o pipefail -c

# ---- overridable knobs: `make scrape-all DEFERRED_PASSES=2` ----------------
# No inline comments on these `?=` lines: GNU Make keeps trailing whitespace
# before a `#` as part of the value, so `PROVINCE_DELAY ?= 20   # ...` used to
# set PROVINCE_DELAY to "20   " (with trailing spaces) — which `sleep` then
# rejected as "invalid time interval" on every single province. Comments live
# above the line instead.
PROVINCE     ?= Jawa Barat
START_DATE   ?=
END_DATE     ?=
# In-place retries for a CRASH (exit 1); throttling (exit 4) is deferred instead.
RETRIES ?= 1
# Seconds before an in-place retry of a crashed province.
RETRY_DELAY ?= 30
# Seconds between provinces.
PROVINCE_DELAY ?= 20
# Times to re-run the deferred (throttled) queue at the end.
DEFERRED_PASSES ?= 2
# Seconds to wait before each deferred pass, letting the throttle clear.
DEFERRED_DELAY ?= 600
LOG_DIR      := logs/make-runs

DATE_ARGS :=
ifneq ($(START_DATE),)
DATE_ARGS += --start-date $(START_DATE)
endif
ifneq ($(END_DATE),)
DATE_ARGS += --end-date $(END_DATE)
endif

.PHONY: help install test test-scrape-all verify-config scrape scrape-all \
        discover stats checkpoint clean-jobs ocr-compare clean-pycache

help: ## Show this list
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*## "}; {printf "  %-16s %s\n", $$1, $$2}'

install: ## Install/refresh dependencies into .venv
	$(PYTHON) -m pip install -r requirements.txt

test: ## Run the test suite
	$(PYTHON) -m pytest

verify-config: ## Show the resolved config for PROVINCE (default: all knobs as-is)
	$(PYTHON) -m src verify-config --province "$(PROVINCE)"

scrape: ## Scrape ONE province: make scrape PROVINCE="Jawa Barat"
	$(PYTHON) -m src --province "$(PROVINCE)" $(DATE_ARGS)

scrape-all: ## Scrape every province; throttled ones are deferred and retried at the end. See header comment.
	PYTHON='$(PYTHON)' LOG_DIR='$(LOG_DIR)' \
	RETRIES='$(strip $(RETRIES))' RETRY_DELAY='$(strip $(RETRY_DELAY))' \
	PROVINCE_DELAY='$(strip $(PROVINCE_DELAY))' \
	DEFERRED_PASSES='$(strip $(DEFERRED_PASSES))' DEFERRED_DELAY='$(strip $(DEFERRED_DELAY))' \
	DATE_ARGS='$(DATE_ARGS)' \
	bash scripts/scrape_all.sh

test-scrape-all: ## Verify the batch/deferred-retry logic against a fake scraper (no network)
	bash tests/test_scrape_all.sh

discover: ## Grow config/accounts.json for PROVINCE: make discover PROVINCE="Bali"
	$(PYTHON) -m src discover-accounts --province "$(PROVINCE)" --write

stats: ## Database summary
	$(PYTHON) -m src.storage.main stats

checkpoint: ## What's completed so far, per configured province
	$(PYTHON) -m src.storage.main checkpoint

clean-jobs: ## Processed JSON -> entry-ready TXT: make clean-jobs DATE=2026-08-14
	$(PYTHON) -m src.cleaning.main --date "$(DATE)"

ocr-compare: ## Validate OCR settings against cached images (see recon/README.md)
	$(PYTHON) -m src.ocr.main --dir data/ocr/images --limit 50 --compare-config

clean-pycache: ## Remove __pycache__ / .pytest_cache
	find . -path ./.venv -prune -o -path ./data -prune -o -name '__pycache__' -type d -print0 | xargs -0 rm -rf
	rm -rf .pytest_cache
