"""Constrained JSON extraction against private llama-server or external OpenAI/Azure OpenAI fallback."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

DEFAULT_LLM_MODEL = "lfm2.5-350m"
AZURE_DEFAULT_API_VERSION = "2025-04-01-preview"
LLM_TIMEOUT_SECONDS = 45.0
LLM_RETRY_DELAY_SECONDS = 1.5
LLM_MAX_WAKE_RETRIES = 4
_RETRYABLE_STATUSES = frozenset({502, 503, 504})
_REASONING_MODEL_RE = re.compile(r"^(?:o[134]|gpt-[56])", re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$")

SYSTEM_PROMPT = (
    "Extract receipt items and totals into JSON. "
    "Copy integer prices literally; do not divide or calculate. "
    "Use line_total for the total price shown on each item row. "
    "Ignore Cash, QRIS, Debit, and Change lines. "
    "Use 0 when absent."
)

_NUMERIC_KEYS = ("subtotal", "discount", "service_charge", "pb1", "grand_total")

LLM_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", *_NUMERIC_KEYS],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "qty", "line_total"],
                "properties": {
                    "name": {"type": "string"},
                    "qty": {"type": "number"},
                    "line_total": {"type": "number"},
                },
            },
        },
        "subtotal": {"type": "number"},
        "discount": {"type": "number"},
        "service_charge": {"type": "number"},
        "pb1": {"type": "number"},
        "grand_total": {"type": "number"},
    },
}

class LLMClientError(RuntimeError):
    """Raised when llama-server is unreachable or returns invalid extraction JSON."""


def _validate_extraction(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or "items" not in data or any(k not in data for k in _NUMERIC_KEYS):
        raise LLMClientError("LLM JSON missing required receipt fields")
    if not isinstance(data["items"], list):
        raise LLMClientError("LLM JSON 'items' must be a list")
    for item in data["items"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("qty"), (int, float))
            or not isinstance(item.get("line_total"), (int, float))
        ):
            raise LLMClientError("LLM JSON contains malformed item entry")
    for key in _NUMERIC_KEYS:
        if not isinstance(data[key], (int, float)):
            raise LLMClientError(f"LLM JSON field '{key}' must be numeric")
    return data


def _is_azure_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host.endswith(".azure.com") or host.endswith(".azure-api.net")


def resolve_llm_url(llm_url: str, model: str = DEFAULT_LLM_MODEL) -> str:
    """Expand a bare Azure OpenAI resource URL into its chat/completions deployment URL."""
    url = llm_url.strip()
    parsed = urlparse(url)
    if _is_azure_url(url) and parsed.path.strip("/") == "" and model:
        return f"{url.rstrip('/')}/openai/deployments/{model}/chat/completions?api-version={AZURE_DEFAULT_API_VERSION}"
    return url


def _build_auth_headers(llm_url: str, api_key: str) -> dict[str, str]:
    key = api_key.strip()
    if not key:
        return {}
    return {"api-key": key} if _is_azure_url(llm_url) else {"Authorization": f"Bearer {key}"}


async def extract_receipt(
    preprocessed_text: str,
    *,
    llm_url: str,
    client: httpx.AsyncClient,
    api_key: str = "",
    model: str = DEFAULT_LLM_MODEL,
    image_jpeg: bytes | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Call llama-server or Azure/OpenAI with strict json_schema (optional vision + text fallback)."""
    if not preprocessed_text.strip() and image_jpeg is None:
        return {"items": [], "subtotal": 0, "discount": 0, "service_charge": 0, "pb1": 0, "grand_total": 0}

    endpoint = resolve_llm_url(llm_url, model)
    headers = _build_auth_headers(endpoint, api_key)

    def _make_payload(use_vision: bool) -> dict[str, Any]:
        if use_vision and image_jpeg is not None:
            b64 = base64.b64encode(image_jpeg).decode("ascii")
            prompt = (
                f"Extract receipt items and totals from this receipt image.\nOCR reference:\n{preprocessed_text}"
                if preprocessed_text.strip()
                else "Extract receipt items and totals from this receipt image."
            )
            user_content: Any = [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"}},
            ]
        else:
            user_content = preprocessed_text
        active_model = model or DEFAULT_LLM_MODEL
        body: dict[str, Any] = {
            "model": active_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "receipt_extraction",
                    "strict": True,
                    "schema": LLM_JSON_SCHEMA,
                },
            },
        }
        if _REASONING_MODEL_RE.match(active_model):
            # GPT-5/GPT-6/o-series models reject legacy max_tokens and temperature.
            body["max_completion_tokens"] = 2048
            body["reasoning_effort"] = "none"
        else:
            body["temperature"] = 0
            body["max_tokens"] = 1024
        return body

    use_vision = image_jpeg is not None
    for attempt in range(LLM_MAX_WAKE_RETRIES + 1):
        try:
            resp = await client.post(
                endpoint, json=_make_payload(use_vision), headers=headers, timeout=LLM_TIMEOUT_SECONDS
            )
        except httpx.TimeoutException as exc:
            raise LLMClientError(f"LLM service timed out: {exc}") from exc
        except httpx.TransportError as exc:
            if attempt < LLM_MAX_WAKE_RETRIES:
                logger.warning("LLM request failed (%s); retrying in %.1fs", type(exc).__name__, LLM_RETRY_DELAY_SECONDS)
                await sleep(LLM_RETRY_DELAY_SECONDS)
                continue
            raise LLMClientError(f"LLM service unavailable: {exc}") from exc

        if resp.status_code in _RETRYABLE_STATUSES:
            if attempt < LLM_MAX_WAKE_RETRIES:
                logger.warning("LLM returned HTTP %s (cold wake); retrying in %.1fs", resp.status_code, LLM_RETRY_DELAY_SECONDS)
                await sleep(LLM_RETRY_DELAY_SECONDS)
                continue
            raise LLMClientError(f"LLM service returned HTTP {resp.status_code}")

        # Auto-downgrade to text-only once if the configured Azure/OpenAI deployment doesn't support vision.
        if resp.status_code == 400 and use_vision and preprocessed_text.strip():
            logger.warning("Vision request rejected (HTTP 400); falling back to text-only extraction")
            use_vision = False
            continue

        if resp.status_code >= 400:
            raise LLMClientError(f"LLM service rejected request with HTTP {resp.status_code}")

        try:
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = json.loads(_FENCE_RE.sub("", content).strip())
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMClientError(f"Invalid JSON from LLM service: {exc}") from exc

        return _validate_extraction(parsed)

    raise LLMClientError("LLM extraction failed")
