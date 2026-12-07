"""FastAPI application exposing POST /parse-receipt."""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable

import httpx
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware

from app.llm_client import DEFAULT_LLM_MODEL, LLMClientError, LLM_TIMEOUT_SECONDS, extract_receipt
from app.ocr import ImageDecodeError, encode_jpeg_for_vision, load_ocr_engine
from app.postprocessor import parse_preprocessed_receipt, reconcile_receipt
from app.preprocessor import preprocess_receipt

logger = logging.getLogger(__name__)

DEFAULT_LLM_URL = "http://llm.railway.internal:8080/v1/chat/completions"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB cap to protect container RAM
_RATE_WINDOW_SECONDS = 3600.0
_MAX_TRACKED_IPS = 2048
_ALLOWED_MIME = frozenset({"", "application/octet-stream", "image/jpeg", "image/jpg", "image/png", "image/webp"})


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _allow_fallback_call(buckets: dict[str, deque[float]], ip: str, limit: int) -> bool:
    if limit <= 0:
        return True
    now = time.monotonic()
    cutoff = now - _RATE_WINDOW_SECONDS
    q = buckets.get(ip)
    if q is None:
        if len(buckets) >= _MAX_TRACKED_IPS:
            buckets.clear()
        q = deque()
        buckets[ip] = q
    while q and q[0] <= cutoff:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def create_app(
    *,
    ocr_fn: Callable[[bytes], list[dict[str, Any]]] | None = None,
    extract_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
    llm_rate_limit: int | None = None,
) -> FastAPI:
    llm_url = os.getenv("LLM_URL", DEFAULT_LLM_URL).strip()
    llm_api_key = os.getenv("LLM_API_KEY", "").strip()
    llm_model = os.getenv("LLM_MODEL", DEFAULT_LLM_MODEL).strip() or DEFAULT_LLM_MODEL
    vision_env = os.getenv("LLM_VISION", "auto").strip().lower()
    use_vision = bool(llm_api_key) if vision_env in ("", "auto") else vision_env in ("1", "true", "yes")
    effective_rate_limit = (
        llm_rate_limit
        if llm_rate_limit is not None
        else (max(0, int(os.getenv("LLM_RATE_LIMIT", "30"))) if llm_api_key else 0)
    )
    cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()] or ["*"]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned_ocr = load_ocr_engine() if ocr_fn is None else None
        http_client: httpx.AsyncClient | None = None
        if extract_fn is None:
            client = httpx.AsyncClient(timeout=httpx.Timeout(LLM_TIMEOUT_SECONDS))
            http_client = client

            # Never ping llm on startup so Railway Serverless stays asleep until traffic arrives.
            async def active_extract(text: str, image_jpeg: bytes | None = None) -> dict[str, Any]:
                return await extract_receipt(
                    text,
                    llm_url=llm_url,
                    client=client,
                    api_key=llm_api_key,
                    model=llm_model,
                    image_jpeg=image_jpeg,
                )
        else:
            async def active_extract(text: str, image_jpeg: bytes | None = None) -> dict[str, Any]:
                return await extract_fn(text)
        app.state.ocr_fn = ocr_fn or owned_ocr
        app.state.ocr_sem = asyncio.Semaphore(1)
        app.state.extract_fn = active_extract
        app.state.rate_buckets = {}
        try:
            yield
        finally:
            if http_client is not None:
                await http_client.aclose()
            if owned_ocr is not None:
                owned_ocr.close()

    app = FastAPI(title="Splitto Receipt Parser API", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/parse-receipt")
    async def parse_receipt(
        request: Request,
        file: UploadFile | None = File(default=None),
        image: UploadFile | None = File(default=None),
    ) -> dict[str, Any]:
        upload = file or image
        if upload is None:
            raise HTTPException(status_code=400, detail="Send receipt image in multipart field 'file' or 'image'.")

        mime = (upload.content_type or "").split(";")[0].strip().lower()
        if mime not in _ALLOWED_MIME and not mime.startswith("image/"):
            raise HTTPException(status_code=400, detail=f"Unsupported content type '{mime}'.")

        try:
            raw_bytes = await upload.read(max_upload_bytes + 1)
        finally:
            await upload.close()

        if not raw_bytes:
            raise HTTPException(status_code=400, detail="Uploaded image file is empty.")
        if len(raw_bytes) > max_upload_bytes:
            raise HTTPException(status_code=413, detail=f"Image exceeds {max_upload_bytes} bytes.")

        try:
            # Serialize OCR to 1 request at a time so concurrent uploads stay under 512 MiB RAM.
            async with app.state.ocr_sem:
                ocr_boxes = await asyncio.to_thread(app.state.ocr_fn, raw_bytes)
        except ImageDecodeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        preprocessed, raw_ocr_text, payments = preprocess_receipt(ocr_boxes)
        parsed = parse_preprocessed_receipt(preprocessed)
        if parsed is not None:
            if payments:
                parsed["payments"] = payments
            return parsed

        if not _allow_fallback_call(app.state.rate_buckets, _client_ip(request), effective_rate_limit):
            raise HTTPException(status_code=429, detail="Fallback scan rate limit exceeded. Please retry later.")

        image_jpeg: bytes | None = None
        if use_vision and extract_fn is None:
            try:
                image_jpeg = await asyncio.to_thread(encode_jpeg_for_vision, raw_bytes)
            except ImageDecodeError:
                image_jpeg = None

        # Capable external LLMs (Azure/OpenAI) see unstripped OCR + optional image; local 350M sees clean canonical lines.
        fallback_text = raw_ocr_text if llm_api_key else preprocessed
        try:
            extraction = await app.state.extract_fn(fallback_text, image_jpeg)
        except LLMClientError as exc:
            logger.error("Receipt LLM extraction failed: %s", exc)
            raise HTTPException(status_code=502, detail="Receipt parsing model failed. Please retry.") from exc

        result = reconcile_receipt(extraction)
        if payments:
            result["payments"] = payments
        return result

    return app


app = create_app()
