"""
Provider Gateway for Groq's LLM chat completions API (llm category). Only
file allowed to call this vendor's API directly.
"""

import json
import time

import httpx

from app.core.config import settings
from app.integrations._shared.circuit_breaker import CircuitBreaker, with_failover
from app.observability.service import trace_provider_call

_breaker = CircuitBreaker("llm")


def circuit_state() -> str:
    return _breaker.state.value

_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
_MODELS_URL = "https://api.groq.com/openai/v1/models"
_DEFAULT_MODEL = "openai/gpt-oss-120b"


def _model() -> str:
    return (getattr(settings, "groq_model", "") or _DEFAULT_MODEL).strip() or _DEFAULT_MODEL


def _model_version() -> str:
    return f"groq/{_model()}"


# Backward-compat name used elsewhere for logging/telemetry.
MODEL_VERSION = _model_version()


def health_check() -> dict:
    """Real reachability check - lists available models, the cheapest
    authenticated call Groq offers (no completion tokens spent)."""
    if not settings.groq_api_key:
        return {"configured": False, "ok": False, "detail": None}
    try:
        response = httpx.get(
            _MODELS_URL, headers={"Authorization": f"Bearer {settings.groq_api_key}"}, timeout=10.0
        )
        response.raise_for_status()
        return {"configured": True, "ok": True, "detail": None}
    except httpx.HTTPError as e:
        return {"configured": True, "ok": False, "detail": str(e)}

_SUMMARY_SYSTEM_PROMPT = (
    "You analyze voicemail and call transcripts for a business communications "
    'platform. Return ONLY a JSON object with these keys: "summary" (a concise '
    '1-3 sentence summary of the caller\'s intent), "language" (the ISO 639-1 code '
    'of the transcript\'s language, e.g. "en", or null if you cannot tell), '
    '"urgency" (one of "low", "medium", "high"), "action_items" (a JSON array of '
    "short strings, one per concrete action requested or implied - empty array if "
    'none), "suggested_follow_up" (one sentence suggesting what the business should '
    'do next, or null if nothing beyond acknowledging the message). Never invent '
    "details not present in the transcript."
)

_QUALIFICATION_SYSTEM_PROMPT = (
    "Extract caller qualification data from a business phone receptionist transcript. "
    'Return ONLY a JSON object with these keys: "name" (string or null), "company" '
    '(string or null), "reason" (short string, a few words, summarizing why they '
    'called, or null), "summary" (a single, complete, natural-language sentence '
    "narrating the call for a business owner reading a call log â€” e.g. \"Jordan Lee "
    "from Acme Corp called about a delayed shipment and asked for a callback today.\" "
    'Always a full sentence, never a fragment, or null if there is nothing to summarize), '
    '"urgency" (one of "low", "medium", "high"), "callback_preference" (string or '
    "null, e.g. a phone number or \"email\" if mentioned), \"is_likely_spam\" (boolean - "
    "true if the transcript matches a known spam/scam/robocall pattern: an unsolicited "
    "sales pitch unrelated to this business, a fake prize/refund/warranty claim, an "
    "impersonation of a government agency or bank asking for payment or personal "
    "details, or a generic pre-recorded-sounding script with no specific reason for "
    'calling THIS business), "spam_reason" (a short phrase naming which pattern matched, '
    'or null if is_likely_spam is false). Never invent information not present in the '
    "transcript. Never make commitments, quote prices, or give legal/financial/medical "
    "advice â€” you are only extracting structured data."
)


class LLMError(Exception):
    """Raised instead of letting an httpx/vendor-specific exception escape this module."""


def _is_provider_failure(e: Exception) -> bool:
    """Passed as with_failover's is_breaker_failure - _breaker is a single
    process-wide instance shared by every LLM request on the platform
    (summarization AND receptionist qualification), so what counts as a
    "failure" here matters beyond just this one request. An LLMError raised
    in this module wraps one of two very different original exceptions via
    `from e` (e.__cause__):

    - an httpx.HTTPError: an httpx.HTTPStatusError carries the real HTTP
      status Groq returned via `.response.status_code` - a 4xx means Groq
      understood and rejected THIS specific request, not that Groq itself
      is unhealthy. An httpx.RequestError (timeout/connection/DNS failure)
      has no `.response` at all - nothing HTTP to inspect, which does count
      as a real provider-health signal. Mirrors twilio.py's
      _is_provider_failure: 5xx or no status at all trips the breaker, 4xx
      doesn't.
    - a json.JSONDecodeError: Groq answered successfully (HTTP 200) but the
      model's own completion wasn't valid JSON for THIS transcript - a
      one-off model-output quirk, not a signal Groq itself is down. Never a
      breaker failure."""
    cause = getattr(e, "__cause__", None)
    if isinstance(cause, json.JSONDecodeError):
        return False
    status = getattr(getattr(cause, "response", None), "status_code", None)
    return status is None or status >= 500


# Imported after LLMError is defined - _secondary_stub imports it back from
# this module, which would otherwise be a circular import.
from app.integrations.llm import _secondary_stub as secondary  # noqa: E402


def extract_conversation_summary(transcript: str) -> dict:
    """Structured call/voicemail intelligence (Architecture doc Â§2.3 Phase 1
    AI: "language detection... AI-generated action extraction"; Roadmap Â§2:
    "summary, language detection, suggested follow-up"). Returns a dict with
    summary/language/urgency/action_items/suggested_follow_up - same
    structured-JSON pattern as extract_receptionist_qualification, rather
    than one prose blob."""
    if not settings.groq_api_key:
        raise LLMError("Groq API key is not configured")

    def _primary() -> dict:
        try:
            with trace_provider_call("groq_llm", "extract_conversation_summary"):
                response = httpx.post(
                    _CHAT_COMPLETIONS_URL,
                    headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                    json={
                        "model": _model(),
                        "messages": [
                            {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
                            {"role": "user", "content": transcript},
                        ],
                        "temperature": 0.2,
                        "response_format": {"type": "json_object"},
                    },
                    timeout=30.0,
                )
                response.raise_for_status()
        except httpx.HTTPError as e:
            raise LLMError(f"Groq summarization request failed: {e}") from e

        content = response.json()["choices"][0]["message"]["content"]
        try:
            return json.loads(content)
        except json.JSONDecodeError as e:
            raise LLMError(f"Groq returned non-JSON summary output: {content!r}") from e

    secondary_fn = (
        (lambda: secondary.extract_conversation_summary(transcript)) if settings.llm_failover_enabled else None
    )
    return with_failover(_breaker, _primary, secondary_fn, LLMError, _is_provider_failure)


def extract_receptionist_qualification(transcript: str) -> dict:
    if not settings.groq_api_key:
        raise LLMError("Groq API key is not configured")

    def _primary() -> dict:
        try:
            with trace_provider_call("groq_llm", "extract_receptionist_qualification"):
                response = httpx.post(
                    _CHAT_COMPLETIONS_URL,
                    headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                    json={
                        "model": _model(),
                        "messages": [
                            {"role": "system", "content": _QUALIFICATION_SYSTEM_PROMPT},
                            {"role": "user", "content": transcript},
                        ],
                        "temperature": 0.1,
                        "response_format": {"type": "json_object"},
                    },
                    timeout=30.0,
                )
                response.raise_for_status()
        except httpx.HTTPError as e:
            raise LLMError(f"Groq qualification extraction failed: {e}") from e

        content = response.json()["choices"][0]["message"]["content"]
        try:
            return json.loads(content)
        except json.JSONDecodeError as e:
            raise LLMError(f"Groq returned non-JSON qualification output: {content!r}") from e

    secondary_fn = (
        (lambda: secondary.extract_receptionist_qualification(transcript)) if settings.llm_failover_enabled else None
    )
    return with_failover(_breaker, _primary, secondary_fn, LLMError, _is_provider_failure)


def answer_general_question(question: str, *, system_prompt: str, timeout: float = 12.0) -> str:
    """Plain-text general answer for the public assistant (no JSON mode)."""
    if not settings.groq_api_key:
        raise LLMError("Groq API key is not configured")

    last_err: Exception | None = None
    for attempt in range(3):
        try:
            with trace_provider_call("groq_llm", "answer_general_question"):
                response = httpx.post(
                    _CHAT_COMPLETIONS_URL,
                    headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                    json={
                        "model": _model(),
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": question[:1000]},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 220,
                    },
                    timeout=timeout,
                )
            if response.status_code == 429 or response.status_code >= 500:
                last_err = LLMError(f"Groq general answer request failed: HTTP {response.status_code}")
                if attempt < 2:
                    time.sleep(0.6 * (2 ** attempt))
                    continue
                raise last_err
            response.raise_for_status()
            data = response.json()
            return ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
        except (httpx.TimeoutException, httpx.NetworkError) as e:
            last_err = e
            if attempt < 2:
                time.sleep(0.6 * (2 ** attempt))
                continue
            raise LLMError(f"Groq general answer request failed: {e}") from e
        except httpx.HTTPError as e:
            raise LLMError(f"Groq general answer request failed: {e}") from e
    raise LLMError(f"Groq general answer request failed: {last_err}")
