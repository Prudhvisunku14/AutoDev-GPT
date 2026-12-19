"""Gemini's generateContent API behind the same LLMClient interface as OpenAI. Plain httpx, no SDK.

The key travels only in the x-goog-api-key header, never in a URL. One call is one request: waiting and falling back are the
router's job (router.py), which needs to know exactly what a refusal means, so this module's main work besides the request
itself is telling a short rate limit from a used-up daily quota.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Any

import httpx

from app.core.egress import EgressPolicy
from app.llm.transcript import as_text
from app.orchestrator.llm_client import FunctionCall, LLMError, LLMErrorKind, LLMRequest, LLMResponse, Usage

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DAILY_QUOTA = "daily_quota_exhausted"
RATE_LIMITED = "rate_limit_exceeded"
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)s$")
_CUT_OFF = "MAX_TOKENS"
# JSON Schema keywords Gemini's function declarations take. Everything else (pattern, additionalProperties, minLength…) is
# dropped: the tool executor validates every argument again, whichever model produced it.
_SCALARS = ("type", "description", "enum", "format", "minimum", "maximum", "minItems", "maxItems")


def to_gemini_schema(schema: dict[str, Any], definitions: dict[str, Any] | None = None) -> dict[str, Any]:
    """An OpenAI strict schema as Gemini's OpenAPI subset: references inlined, `X or null` written as nullable."""
    defs = definitions if definitions is not None else schema.get("$defs", {})
    if "$ref" in schema:
        merged = {**defs[schema["$ref"].rsplit("/", 1)[-1]], **{k: v for k, v in schema.items() if k != "$ref"}}
        return to_gemini_schema(merged, defs)
    options = schema.get("anyOf") or schema.get("oneOf")
    if options:
        real = [o for o in options if o.get("type") != "null"]
        found = to_gemini_schema(real[0], defs) if len(real) == 1 else {"anyOf": [to_gemini_schema(o, defs) for o in real]}
        if len(real) < len(options):
            found["nullable"] = True
        if "description" in schema:
            found["description"] = schema["description"]
        return found
    kind = schema.get("type")
    result = {k: schema[k] for k in _SCALARS if k in schema}
    if isinstance(kind, list):
        result["type"] = next(t for t in kind if t != "null")
        result["nullable"] = "null" in kind
    if "const" in schema:
        result.setdefault("type", "string")
        result["enum"] = [schema["const"]]
    if "enum" in result:
        result["enum"] = [v for v in result["enum"] if v is not None]
    if result.get("format") not in (None, "date-time", "enum"):
        del result["format"]
    if "properties" in schema:
        result["properties"] = {name: to_gemini_schema(value, defs) for name, value in schema["properties"].items()}
        result["propertyOrdering"] = list(schema["properties"])
        if schema.get("required"):
            result["required"] = list(schema["required"])
    if "items" in schema:
        result["items"] = to_gemini_schema(schema["items"], defs)
    return result


class GeminiClient:
    """One Gemini model."""

    def __init__(self, api_key: str, model: str, *, max_output_tokens: int, reasoning: str | None, timeout: float, egress: EgressPolicy, http_client: httpx.Client | None = None) -> None:
        self._key = api_key
        self._model = model
        self._cap = max_output_tokens
        self._reasoning = reasoning
        self._egress = egress
        self._http = http_client or httpx.Client(timeout=timeout, follow_redirects=False)

    def create(self, request: LLMRequest) -> LLMResponse:
        url = f"{GEMINI_BASE_URL}/models/{self._model}:generateContent"
        if not self._egress.check("backend", url).allowed:
            raise LLMError(LLMErrorKind.CONFIG, "the egress allowlist does not allow generativelanguage.googleapis.com for the backend")
        try:
            answer = self._http.post(url, json=self._body(request), headers={"x-goog-api-key": self._key})
        except httpx.TimeoutException:
            raise LLMError(LLMErrorKind.TIMEOUT, "the Gemini request timed out") from None
        except httpx.HTTPError as exc:
            raise LLMError(LLMErrorKind.TRANSIENT, f"could not reach the Gemini API ({type(exc).__name__})") from None
        if answer.status_code != 200:
            raise _refusal(answer)
        try:
            return _parse(answer.json())
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise LLMError(LLMErrorKind.UNEXPECTED, f"Gemini's answer could not be read ({type(exc).__name__})") from None

    def _body(self, request: LLMRequest) -> dict[str, Any]:
        items = request.full_input() if request.history else request.input
        config: dict[str, Any] = {"maxOutputTokens": request.max_output_tokens or self._cap}
        if self._reasoning is not None:
            config["thinkingConfig"] = {"thinkingLevel": self._reasoning}
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": request.instructions}]},
            "contents": [{"role": "user", "parts": [{"text": as_text(items)}]}],
            "generationConfig": config,
        }
        if request.tools:
            body["tools"] = [{"functionDeclarations": [
                {"name": t["name"], "description": t.get("description", ""), "parameters": to_gemini_schema(t["parameters"])} for t in request.tools
            ]}]  # fmt: skip
            body["toolConfig"] = {"functionCallingConfig": {"mode": "ANY"}}
        return body


def _parse(data: dict[str, Any]) -> LLMResponse:
    usage = data.get("usageMetadata") or {}
    counted = Usage(
        input_tokens=int(usage.get("promptTokenCount") or 0),
        output_tokens=int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0),  # thinking is billed as output
        cached_input_tokens=int(usage.get("cachedContentTokenCount") or 0),
    )
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason") or "no reason given"
        raise LLMError(LLMErrorKind.UNEXPECTED, f"Gemini returned no answer: {reason}")
    finish = str(candidates[0].get("finishReason") or "STOP")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    answer_id = str(data.get("responseId") or secrets.token_hex(8))
    calls = [
        FunctionCall(call_id=f"gem_{answer_id[:40]}_{i}", name=str(p["functionCall"]["name"]), arguments=json.dumps(p["functionCall"].get("args") or {}, ensure_ascii=False))
        for i, p in enumerate(parts)
        if "functionCall" in p
    ]
    text = "\n".join(p["text"] for p in parts if isinstance(p.get("text"), str) and not p.get("thought"))
    # One call per turn, as with OpenAI's parallel_tool_calls=false: later calls were made without seeing the first one's result.
    cut_off = finish == _CUT_OFF
    return LLMResponse(id=answer_id, function_calls=[] if cut_off else calls[:1], text=text, usage=counted, status="incomplete" if cut_off else "completed",
                       incomplete_reason="max_output_tokens" if cut_off else None)  # fmt: skip


def _refusal(answer: httpx.Response) -> LLMError:
    """What a non-200 answer means. Google's message is shortened, and it never holds the key."""
    status = answer.status_code
    try:
        error = answer.json().get("error") or {}
    except (ValueError, AttributeError):
        error = {}
    error = error if isinstance(error, dict) else {}
    message = str(error.get("message") or "")[:300]
    details = [d for d in error.get("details") or [] if isinstance(d, dict)]
    reasons = {str(d.get("reason")) for d in details}
    if status == 429:
        quota_ids = " ".join(str(v.get("quotaId", "")) for d in details for v in d.get("violations") or [] if isinstance(v, dict))
        delay = next((float(m[1]) for d in details if (m := _DURATION.match(str(d.get("retryDelay", ""))))), None)
        if "PerDay" in quota_ids:
            return LLMError(LLMErrorKind.QUOTA, f"Gemini's daily quota is used up: {message}", status_code=status, code=DAILY_QUOTA)
        return LLMError(LLMErrorKind.RATE_LIMIT, f"Gemini rate limit: {message}", status_code=status, code=RATE_LIMITED, retry_after=delay)
    if status in (401, 403) or "API_KEY_INVALID" in reasons:
        return LLMError(LLMErrorKind.AUTH, f"Gemini rejected the key or it lacks access ({status}): {message}", status_code=status)
    if status == 404:
        return LLMError(LLMErrorKind.MODEL_NOT_FOUND, f"Gemini does not know this model: {message}", status_code=status)
    if status >= 500:
        return LLMError(LLMErrorKind.TRANSIENT, f"Gemini server error ({status})", status_code=status)
    if 400 <= status < 500:
        return LLMError(LLMErrorKind.BAD_REQUEST, f"Gemini refused the request ({status}): {message}", status_code=status)
    return LLMError(LLMErrorKind.UNEXPECTED, f"Gemini answered {status}", status_code=status)
