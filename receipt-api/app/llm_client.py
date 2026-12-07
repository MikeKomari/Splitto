"""Constrained JSON extraction against private llama-server (LFM2.5-350M)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)

LLM_TIMEOUT_SECONDS = 30.0
LLM_RETRY_DELAY_SECONDS = 1.5
_RETRYABLE_STATUSES = frozenset({502, 503, 504})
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


async def extract_receipt(
    preprocessed_text: str,
    *,
    llm_url: str,
    client: httpx.AsyncClient,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Call llama-server with strict json_schema and one cold-wake retry."""
    if not preprocessed_text.strip():
        return {"items": [], "subtotal": 0, "discount": 0, "service_charge": 0, "pb1": 0, "grand_total": 0}

    payload = {
        "model": "lfm2.5-350m",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": preprocessed_text},
        ],
        "temperature": 0,
        "max_tokens": 1024,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "receipt_extraction",
                "strict": True,
                "schema": LLM_JSON_SCHEMA,
            },
        },
    }

    for attempt in range(2):
        try:
            resp = await client.post(llm_url, json=payload, timeout=LLM_TIMEOUT_SECONDS)
        except httpx.TransportError as exc:
            if attempt == 0:
                logger.warning("LLM request failed (%s); retrying in %.1fs", type(exc).__name__, LLM_RETRY_DELAY_SECONDS)
                await sleep(LLM_RETRY_DELAY_SECONDS)
                continue
            raise LLMClientError(f"LLM service unavailable: {exc}") from exc

        if resp.status_code in _RETRYABLE_STATUSES:
            if attempt == 0:
                logger.warning("LLM returned HTTP %s (cold wake); retrying in %.1fs", resp.status_code, LLM_RETRY_DELAY_SECONDS)
                await sleep(LLM_RETRY_DELAY_SECONDS)
                continue
            raise LLMClientError(f"LLM service returned HTTP {resp.status_code}")

        if resp.status_code >= 400:
            raise LLMClientError(f"LLM service rejected request with HTTP {resp.status_code}")

        try:
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = json.loads(_FENCE_RE.sub("", content).strip())
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMClientError(f"Invalid JSON from LLM service: {exc}") from exc

        return _validate_extraction(parsed)

    raise LLMClientError("LLM extraction failed")
