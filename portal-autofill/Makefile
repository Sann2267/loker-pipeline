# portal-autofill -- fill portal.example/marketer/job-create from loker-search output.
#
# Preview is the default and sends nothing. Submitting is opt-in, one vacancy
# at a time, and every success is recorded so a re-run cannot double-post.
#
# Credentials live in .env (gitignored). Copy .env.example and fill it in.

PYTHON := venv/bin/python
SHELL  := bash
.ONESHELL:
.SHELLFLAGS := -eu -o pipefail -c

# No inline comments on these `?=` lines: GNU Make keeps the whitespace before
# a trailing `#` as part of the value.
DATE ?=
PROVINCE ?=
LIMIT ?= 0
DELAY ?= 4

PROVINCE_ARG :=
ifneq ($(PROVINCE),)
PROVINCE_ARG := --province "$(PROVINCE)"
endif

.PHONY: help install recon reference preview submit submit-one test clean-pycache

help: ## Show this list
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*## "}; {printf "  %-14s %s\n", $$1, $$2}'

install: ## Install dependencies into venv/
	$(PYTHON) -m pip install -r requirements.txt

recon: ## Dump the live job-create form (fields, required flags, dropdowns)
	$(PYTHON) -m src.form_recon

reference: ## Rebuild the category/province/subcategory/regency id snapshot
	$(PYTHON) -m src.reference --refresh

posted: ## List what is already on portal.example (refreshes the dedup snapshot)
	 -m src.existing --show

preview: ## Dry run, sends nothing: make preview DATE=2026-08-24 [PROVINCE=Lampung]
	@test -n "$(DATE)" || { echo 'DATE is required, e.g. make preview DATE=2026-08-24'; exit 2; }
	$(PYTHON) -m src.main --date "$(DATE)" $(PROVINCE_ARG) --limit $(LIMIT)

submit-one: ## Submit exactly ONE vacancy, to check the result by hand first
	@test -n "$(DATE)" || { echo 'DATE is required'; exit 2; }
	$(PYTHON) -m src.main --date "$(DATE)" $(PROVINCE_ARG) --limit 1 --submit

submit: ## Submit for real: make submit DATE=2026-08-24 [PROVINCE=Lampung] [LIMIT=20]
	@test -n "$(DATE)" || { echo 'DATE is required'; exit 2; }
	@echo 'Submitting to the LIVE portal.example account. Ctrl-C within 5s to abort.'
	@sleep 5
	$(PYTHON) -m src.main --date "$(DATE)" $(PROVINCE_ARG) --limit $(LIMIT) --delay $(DELAY) --submit

test: ## Run the test suite
	$(PYTHON) -m pytest

clean-pycache: ## Remove __pycache__ / .pytest_cache
	find . -path ./venv -prune -o -name '__pycache__' -type d -print0 | xargs -0 rm -rf
	rm -rf .pytest_cache
