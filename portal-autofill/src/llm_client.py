"""A small Groq client for the re-clean pass (``src.reclean``).

Same shape as loker-search's ``src/cleaning/llm.py``: OpenAI-compatible chat
completions on Groq's free tier, several models tried in order, a 429 cools
that model down and the next one answers, JSON mode, no reasoning tokens.
Kept separate because the two projects have separate environments and this
one only needs the transport.

The key comes from ``GROQ_API_KEY`` in the environment or ``<project>/.env``
(gitignored, next to the portal credentials).
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("llm")

ROOT = Path(__file__).resolve().parents[1]
URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_MODELS = (
    "openai/gpt-oss-120b",
    "qwen/qwen3.6-27b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
)


class LLMError(Exception):
    pass


class LLMRateLimited(LLMError):
    def __init__(self, model: str, retry_after: float):
        super().__init__(f"{model}: rate limited, retry after {retry_after:.0f}s")
        self.retry_after = retry_after


class LLMUnavailable(Exception):
    pass


def load_api_key(env_path: Path | None = None) -> Optional[str]:
    value = os.environ.get("GROQ_API_KEY")
    if value:
        return value.strip()
    path = env_path or (ROOT / ".env")
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("GROQ_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    return None


def _retry_after(value: Any) -> float:
    try:
        return max(1.0, float(str(value).strip().rstrip("s")))
    except (TypeError, ValueError):
        return 20.0


class GroqClient:
    def __init__(self, api_key: str, models: tuple[str, ...] | list[str] = DEFAULT_MODELS,
                 *, timeout: float = 90.0, max_wait: float = 120.0, prefer_wait: float = 20.0,
                 transport: Any = None):
        self.api_key = api_key
        self.models = list(models)
        self.timeout = timeout
        self.max_wait = max_wait
        self.prefer_wait = prefer_wait
        self.transport = transport or self._http
        self.cooldown: dict[str, float] = {}
        self.stats = {"calls": 0, "rate_limited": 0, "failed": 0, "prompt_tokens": 0,
                      "completion_tokens": 0, "models": {}}

    # -- one HTTP call ----------------------------------------------------------
    def _http(self, model: str, system: str, user: str, max_tokens: int) -> tuple[str, dict]:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        if model.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = "low"
        elif "qwen" in model:
            body["reasoning_effort"] = "none"
        req = urllib.request.Request(
            URL, data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
                     "User-Agent": "portal-autofill/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise LLMRateLimited(model, _retry_after(exc.headers.get("retry-after")))
            raise LLMError(f"{model}: HTTP {exc.code}: {exc.read()[:300].decode('utf-8', 'replace')}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"{model}: {type(exc).__name__}: {exc}")
        try:
            return payload["choices"][0]["message"]["content"] or "", payload.get("usage") or {}
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"{model}: response without content")

    # -- rotation -----------------------------------------------------------------
    def complete_json(self, system: str, user: str, *, max_tokens: int = 1800) -> tuple[dict, str]:
        """Parsed JSON object and the model that produced it. Raises LLMUnavailable."""
        waited = 0.0
        last_resort = self.models[-1] if len(self.models) > 1 else None
        while True:
            now = time.time()
            ready = [m for m in self.models if self.cooldown.get(m, 0.0) <= now]
            reconsider = False
            for model in ready:
                if model == last_resort:
                    now = time.time()
                    soonest = min(self.cooldown.get(m, 0.0) - now for m in self.models[:-1])
                    if 0 < soonest <= self.prefer_wait and waited + soonest <= self.max_wait:
                        time.sleep(soonest)
                        waited += soonest
                        reconsider = True
                        break
                try:
                    content, usage = self.transport(model, system, user, max_tokens)
                except LLMRateLimited as exc:
                    self.cooldown[model] = time.time() + exc.retry_after
                    self.stats["rate_limited"] += 1
                    log.info("%s", exc)
                    continue
                except LLMError as exc:
                    self.cooldown[model] = time.time() + 30.0
                    self.stats["failed"] += 1
                    log.warning("%s", exc)
                    continue
                self.stats["calls"] += 1
                self.stats["models"][model] = self.stats["models"].get(model, 0) + 1
                self.stats["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                self.stats["completion_tokens"] += int(usage.get("completion_tokens") or 0)
                try:
                    data = json.loads(content)
                except ValueError:
                    self.cooldown[model] = time.time() + 5.0
                    self.stats["failed"] += 1
                    log.warning("%s returned unusable JSON", model)
                    continue
                if not isinstance(data, dict):
                    continue
                return data, model
            if reconsider:
                continue
            now = time.time()
            pending = [t - now for t in self.cooldown.values() if t > now]
            if not pending:
                raise LLMUnavailable("tidak ada model yang bisa menjawab")
            wait = max(0.5, min(pending))
            if waited + wait > self.max_wait:
                raise LLMUnavailable(f"semua model kena rate limit, sudah menunggu {waited:.0f}s")
            time.sleep(wait)
            waited += wait

    def summary(self) -> str:
        s = self.stats
        models = ", ".join(f"{m.split('/')[-1]}={n}" for m, n in s["models"].items()) or "-"
        return (f"LLM: {s['calls']} panggilan ({models}) | token {s['prompt_tokens']}+{s['completion_tokens']} | "
                f"rate-limit {s['rate_limited']} | gagal {s['failed']}")
