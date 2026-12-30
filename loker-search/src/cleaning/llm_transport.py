"""HTTP transports for the cleaning-stage extractor: one chat completion per
call, text-only or with the flyer image(s) attached.

Three providers, one shape. Groq and Z.ai speak the OpenAI chat format (an
image is a ``data:`` URL inside the user content); Gemini has its own JSON
(``inline_data`` parts, ``system_instruction``). Every ``complete`` returns
``(content, usage, headers)`` with ``usage`` normalised to ``prompt_tokens``
/ ``completion_tokens``, so the rotation and budget code in ``llm.py`` never
sees a provider name. A 429 becomes :class:`LLMRateLimited` carrying the
provider's retry-after; anything else that is not an answer is
:class:`LLMError`; both cool the model down in the rotation.
"""
from __future__ import annotations

import base64
import datetime as _dt
import json
import re
import urllib.error
import urllib.request
from typing import Any, Optional, Sequence

#: Groq's edge refuses the default urllib agent (HTTP 403, "error code: 1010").
USER_AGENT = "loker-search/1.0"


class LLMError(Exception):
    """One call failed for a reason that another model might not share."""


class LLMRateLimited(LLMError):
    def __init__(self, model: str, retry_after: float):
        super().__init__(f"{model}: rate limited, retry after {retry_after:.0f}s")
        self.model = model
        self.retry_after = retry_after


class LLMUnavailable(Exception):
    """No model can answer right now (no key, every model cooling down, budget spent)."""


class _HTTPFailure(Exception):
    """An HTTP error with its body already read, so it can be inspected twice."""

    def __init__(self, code: int, raw: bytes, headers: Optional[dict] = None):
        super().__init__(f"HTTP {code}")
        self.code = code
        self.raw = raw
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}


_DURATION_RE = re.compile(r"^\s*(?:(\d+)h)?(?:(\d+)m)?(?:([0-9.]+)s?)?\s*$")


def _parse_duration(value: Any) -> Optional[float]:
    """Seconds out of "12", "12.5s", "17m16.8s" or "1h2m3s"; None if it is
    none of those. Groq writes the wait in this h/m/s form when a DAILY
    limit is hit -- reading it as 16.8 s meant hammering an exhausted
    model every few seconds for the rest of the day (job 38, 2026-09-10:
    1,702 rate-limit answers for 389 calls)."""
    m = _DURATION_RE.match(str(value or ""))
    if not m or not any(m.groups()):
        return None
    hours, minutes, seconds = m.groups()
    try:
        return float(hours or 0) * 3600 + float(minutes or 0) * 60 + float(seconds or 0)
    except ValueError:
        return None


def _retry_after(value: Any, default: float = 20.0) -> float:
    parsed = _parse_duration(value)
    return max(1.0, parsed) if parsed is not None else default


def _post_json(url: str, body: dict, headers: dict[str, str], timeout: float) -> tuple[dict, dict]:
    """POST ``body`` as JSON; ``(payload, response headers)``.

    An HTTP error surfaces as :class:`_HTTPFailure` with the body attached;
    transport trouble (DNS, timeout, reset) as the underlying OSError.
    """
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        raise _HTTPFailure(exc.code, exc.read()[:2000], dict(exc.headers.items()))


def _one_line(raw: bytes, limit: int = 300) -> str:
    """An error body as one line, for a log that is read on a dashboard."""
    return re.sub(r"\s+", " ", raw.decode("utf-8", "replace")).strip()[:limit]


def seconds_until_pacific_midnight(now: Optional[_dt.datetime] = None) -> float:
    """Google's free-tier daily quotas reset at midnight Pacific time."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:  # no tzdata: assume PDT
        tz = _dt.timezone(_dt.timedelta(hours=-7))
    now = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(tz)
    midnight = (now + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60.0, (midnight - now).total_seconds() + 60.0)


def _data_url(image: Any) -> str:
    return f"data:{image.mime};base64," + base64.b64encode(image.data).decode("ascii")


def strip_fences(content: str) -> str:
    """The JSON object out of a reply that wrapped it in ``` fences or prose.

    Z.ai's GLM-4.6V answers ```json ... ``` even when asked for JSON only,
    and a model without a JSON mode may put a sentence before the object.
    The first ``{`` to the last ``}`` is the object either way.
    """
    text = (content or "").strip()
    m = re.match(r"^```[A-Za-z]*\s*(.*?)\s*```$", text, re.S)
    if m:
        text = m.group(1).strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            text = text[start:end + 1]
    return text


def parse_json_object(content: str) -> Any:
    """The first JSON object in a reply, whatever follows it.

    Gemini 3.1 flash-lite sometimes appends a second object or a remark
    after the answer ("Extra data: line 36 column 4"); the answer itself is
    intact, so it is read with raw_decode instead of being thrown away.
    Raises ValueError when there is no object at all.
    """
    text = strip_fences(content)
    try:
        return json.loads(text)
    except ValueError:
        start = text.find("{")
        if start < 0:
            raise
        obj, _end = json.JSONDecoder().raw_decode(text[start:])
        return obj


class OpenAICompatTransport:
    """One chat completion against an OpenAI-compatible endpoint (Groq, Z.ai)."""

    def __init__(self, api_key: str, url: str, *, name: str, timeout: float = 90.0,
                 json_mode: bool = True, extra_body: Optional[dict] = None):
        self.api_key = api_key
        self.url = url
        self.name = name
        self.timeout = timeout
        self.json_mode = json_mode
        self.extra_body = dict(extra_body or {})

    def _model_options(self, model: str) -> dict:
        return {}

    def complete(self, model: str, system: str, user: str, *, max_tokens: int,
                 temperature: float = 0.0, images: Sequence[Any] = ()) -> tuple[str, dict, dict]:
        content: Any = user
        if images:
            # Images first, then the text that refers back to "the flyer".
            content = [{"type": "image_url", "image_url": {"url": _data_url(im)}} for im in images]
            content.append({"type": "text", "text": user})
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            **({"response_format": {"type": "json_object"}} if self.json_mode else {}),
            **self.extra_body,
            **self._model_options(model),
        }
        try:
            payload, headers = _post_json(self.url, body, {"Authorization": f"Bearer {self.api_key}"}, self.timeout)
        except _HTTPFailure as exc:
            if exc.code == 429:
                raise LLMRateLimited(model, _retry_after(_retry_hint(exc), default=20.0))
            raise LLMError(f"{model}: HTTP {exc.code}: {_one_line(exc.raw)}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"{model}: {type(exc).__name__}: {exc}")
        try:
            text = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"{model}: response without content")
        return text or "", payload.get("usage") or {}, headers


def _retry_hint(failure: _HTTPFailure) -> Optional[str]:
    """The provider's own wait: the Retry-After header first (Groq sends
    it in seconds), else the "try again in 17m16.8s" phrase in the body."""
    header = failure.headers.get("retry-after")
    if header:
        return header
    m = re.search(r"try again in ([0-9hms.]+)", failure.raw.decode("utf-8", "replace"))
    return m.group(1).rstrip(".") if m else None   # "17m16.8s." ends the sentence


class GroqTransport(OpenAICompatTransport):
    """Groq's OpenAI-compatible endpoint, free tier."""
    URL = "https://api.groq.com/openai/v1/chat/completions"

    def __init__(self, api_key: str, timeout: float = 90.0):
        super().__init__(api_key, self.URL, name="groq", timeout=timeout)

    def _model_options(self, model: str) -> dict:
        # Reasoning models spend the token budget thinking unless told not to;
        # both families accept a knob but spell it differently.
        if model.startswith("openai/gpt-oss"):
            return {"reasoning_effort": "low"}
        if "qwen" in model:
            return {"reasoning_effort": "none"}
        return {}


class ZaiTransport(OpenAICompatTransport):
    """Z.ai (Zhipu) open platform; the Flash models are free.

    GLM-4.6V ignores a JSON response format and fences its answer instead,
    so JSON mode is off and the caller runs :func:`strip_fences`.
    """
    URL = "https://api.z.ai/api/paas/v4/chat/completions"

    def __init__(self, api_key: str, timeout: float = 120.0):
        super().__init__(api_key, self.URL, name="zai", timeout=timeout, json_mode=False,
                         extra_body={"thinking": {"type": "disabled"}})


class OpenRouterTransport(OpenAICompatTransport):
    """OpenRouter; models whose id ends in ":free" cost nothing.

    JSON mode is off: not every free model accepts response_format, so the
    caller's :func:`parse_json_object` reads the reply instead.
    """
    URL = "https://openrouter.ai/api/v1/chat/completions"

    def __init__(self, api_key: str, timeout: float = 120.0):
        super().__init__(api_key, self.URL, name="openrouter", timeout=timeout, json_mode=False)


class GeminiTransport:
    """Google AI Studio's generateContent, free tier."""
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    name = "gemini"

    def __init__(self, api_key: str, timeout: float = 120.0):
        self.api_key = api_key
        self.timeout = timeout

    @staticmethod
    def _retry_seconds(raw: bytes) -> float:
        """How long this model should rest after a 429.

        The per-minute allowance (15 requests) and the daily one (500) are
        reported under the SAME metric name; only the violation's quotaId
        tells them apart -- "GenerateRequestsPerMinutePerProjectPerModel-
        FreeTier" against the PerDay spelling. Both carry a RetryInfo of
        about half a minute, so a daily quota taken literally means asking
        an exhausted model again every minute until midnight Pacific, when
        it actually resets; and a busy minute mistaken for a daily quota
        throws away the fastest model for the rest of the day, which is
        what happened on 2026-09-13.
        """
        delay, per_day = 30.0, False
        try:
            for detail in json.loads(raw).get("error", {}).get("details", []):
                if not isinstance(detail, dict):
                    continue
                if "retryDelay" in detail:
                    delay = _retry_after(detail["retryDelay"], default=30.0)
                for violation in detail.get("violations") or []:
                    if "perday" in str(violation.get("quotaId", "")).replace("_", "").lower():
                        per_day = True
        except (ValueError, AttributeError, TypeError):
            pass
        return seconds_until_pacific_midnight() if per_day else delay

    def _send(self, url: str, body: dict) -> tuple[dict, dict]:
        return _post_json(url, body, {"x-goog-api-key": self.api_key}, self.timeout)

    def complete(self, model: str, system: str, user: str, *, max_tokens: int,
                 temperature: float = 0.0, images: Sequence[Any] = ()) -> tuple[str, dict, dict]:
        parts: list[dict] = [
            {"inline_data": {"mime_type": im.mime, "data": base64.b64encode(im.data).decode("ascii")}}
            for im in images
        ]
        parts.append({"text": user})
        body = {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
                # Gemini 3 thinks before answering unless told to keep it
                # short; extraction gains nothing from a long think.
                "thinkingConfig": {"thinkingLevel": "low"},
            },
        }
        url = self.URL.format(model=model)
        try:
            try:
                payload, headers = self._send(url, body)
            except _HTTPFailure as exc:
                if exc.code == 400 and b"thinking" in exc.raw.lower():
                    # A model that does not take the thinking knob.
                    body["generationConfig"].pop("thinkingConfig", None)
                    payload, headers = self._send(url, body)
                else:
                    raise
        except _HTTPFailure as exc:
            if exc.code == 429:
                raise LLMRateLimited(model, self._retry_seconds(exc.raw))
            if exc.code == 503:
                # "This model is currently experiencing high demand": a busy
                # moment, not a broken model -- a short pause, no warning.
                raise LLMRateLimited(model, 15.0)
            raise LLMError(f"{model}: HTTP {exc.code}: {_one_line(exc.raw)}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"{model}: {type(exc).__name__}: {exc}")
        try:
            candidate = payload["candidates"][0]
            text = "".join(p.get("text", "") for p in candidate.get("content", {}).get("parts", []))
        except (KeyError, IndexError, TypeError):
            reason = (payload.get("promptFeedback") or {}).get("blockReason")
            raise LLMError(f"{model}: response without content" + (f" ({reason})" if reason else ""))
        meta = payload.get("usageMetadata") or {}
        usage = {
            "prompt_tokens": int(meta.get("promptTokenCount") or 0),
            "completion_tokens": int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0),
        }
        return text, usage, headers
