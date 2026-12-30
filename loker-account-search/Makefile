# loker-account-search -- find Instagram accounts that post Indonesian job vacancies.
#
# Instagram has no anonymous keyword or hashtag search, so 'search' here means:
# generate plausible usernames from place names, fetch each one live, and keep
# only the ones whose own bio and recent posts prove they post loker for that
# province. Nothing is sourced from WebSearch -- an earlier attempt did that and
# 15 of 19 usernames it produced did not exist.
#
# Output feeds the sibling loker-search project: `make export` merges verified
# accounts into ../loker-search/config/accounts.json.

PYTHON   := venv/bin/python3
SHELL    := bash
.ONESHELL:
.SHELLFLAGS := -eu -o pipefail -c

# ---- overridable knobs: `make discover-all PROVINCE_DELAY=60` --------------
# No inline comments on these `?=` lines: GNU Make keeps the whitespace before
# a trailing `#` as part of the value, which breaks `sleep`.
PROVINCE ?= Lampung
# In-place retries for a CRASH (exit 1). Throttling (exit 4) is deferred instead.
RETRIES ?= 1
RETRY_DELAY ?= 30
# Seconds between provinces.
PROVINCE_DELAY ?= 30
# Times to re-run the deferred (throttled) queue at the end.
DEFERRED_PASSES ?= 2
# Seconds to wait before each deferred pass, letting the throttle clear.
DEFERRED_DELAY ?= 900
# Extra args passed through to `research.py discover`.
EXTRA_ARGS ?=
LOG_DIR  := logs/make-runs

.PHONY: help install test discover discover-all coverage export export-all clean-pycache

help: ## Show this list
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*## "}; {printf "  %-16s %s\n", $$1, $$2}'

install: ## Install/refresh dependencies into venv/
	$(PYTHON) -m pip install -r requirements.txt

test: ## Run the test suite
	$(PYTHON) -m pytest

discover: ## Discover accounts for ONE province: make discover PROVINCE="Jawa Barat"
	$(PYTHON) research.py discover --province "$(PROVINCE)" $(EXTRA_ARGS)

discover-all: ## Discover every province; throttled ones are deferred and retried at the end.
	PYTHON='$(PYTHON)' LOG_DIR='$(LOG_DIR)' \
	RETRIES='$(strip $(RETRIES))' RETRY_DELAY='$(strip $(RETRY_DELAY))' \
	PROVINCE_DELAY='$(strip $(PROVINCE_DELAY))' \
	DEFERRED_PASSES='$(strip $(DEFERRED_PASSES))' DEFERRED_DELAY='$(strip $(DEFERRED_DELAY))' \
	EXTRA_ARGS='$(EXTRA_ARGS)' \
	bash scripts/discover_all.sh

coverage: ## Province/regency coverage report: make coverage PROVINCE="Bali"
	$(PYTHON) research.py coverage --province "$(PROVINCE)"

export: ## Merge ONE province's verified accounts into ../loker-search/config/accounts.json
	$(PYTHON) research.py export-accounts --province "$(PROVINCE)"

export-all: ## Merge EVERY discovered province into ../loker-search/config/accounts.json
	@$(PYTHON) tools/list_discovered_provinces.py | while IFS= read -r p; do \
		echo "=== $$p"; \
		$(PYTHON) research.py export-accounts --province "$$p"; \
	done

clean-pycache: ## Remove __pycache__ / .pytest_cache
	find . -path ./venv -prune -o -path ./data -prune -o -name '__pycache__' -type d -print0 | xargs -0 rm -rf
	rm -rf .pytest_cache
