"""FastAPI application exposing POST /parse-receipt."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable

import httpx
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware

from app.llm_client import LLMClientError, LLM_TIMEOUT_SECONDS, extract_receipt
from app.ocr import ImageDecodeError, load_ocr_engine
from app.postprocessor import parse_preprocessed_receipt, reconcile_receipt
from app.preprocessor import preprocess_ocr_boxes

logger = logging.getLogger(__name__)

DEFAULT_LLM_URL = "http://llm.railway.internal:8080/v1/chat/completions"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB cap to protect container RAM
_ALLOWED_MIME = frozenset({"", "application/octet-stream", "image/jpeg", "image/jpg", "image/png", "image/webp"})


def create_app(
    *,
    ocr_fn: Callable[[bytes], list[dict[str, Any]]] | None = None,
    extract_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
) -> FastAPI:
    llm_url = os.getenv("LLM_URL", DEFAULT_LLM_URL).strip()
    cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()] or ["*"]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned_ocr = load_ocr_engine() if ocr_fn is None else None
        http_client: httpx.AsyncClient | None = None
        if extract_fn is None:
            client = httpx.AsyncClient(timeout=httpx.Timeout(LLM_TIMEOUT_SECONDS))
            http_client = client
            # Never ping llm on startup so Railway Serverless stays asleep until traffic arrives.
            active_extract: Callable[[str], Awaitable[dict[str, Any]]] = (
                lambda text: extract_receipt(text, llm_url=llm_url, client=client)
            )
        else:
            active_extract = extract_fn
        app.state.ocr_fn = ocr_fn or owned_ocr
        app.state.extract_fn = active_extract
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
            ocr_boxes = await asyncio.to_thread(app.state.ocr_fn, raw_bytes)
        except ImageDecodeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        preprocessed = preprocess_ocr_boxes(ocr_boxes)
        parsed = parse_preprocessed_receipt(preprocessed)
        if parsed is not None:
            return parsed

        try:
            extraction = await app.state.extract_fn(preprocessed)
        except LLMClientError as exc:
            logger.error("Receipt LLM extraction failed: %s", exc)
            raise HTTPException(status_code=502, detail="Receipt parsing model failed. Please retry.") from exc

        return reconcile_receipt(extraction)

    return app


app = create_app()
