# Service B: Public Receipt Parser API (Pure ONNX Runtime PP-OCRv6_small + FastAPI)
# Zero PaddlePaddle dependencies; OCR weights baked at build time (no Railway Volumes).

FROM python:3.11-slim AS ocr-models

ARG DET_MODEL_URL="https://huggingface.co/PaddlePaddle/PP-OCRv6_small_det_onnx/resolve/main/inference.onnx"
ARG REC_MODEL_URL="https://huggingface.co/PaddlePaddle/PP-OCRv6_small_rec_onnx/resolve/main/inference.onnx"
ARG REC_YML_URL="https://huggingface.co/PaddlePaddle/PP-OCRv6_small_rec_onnx/resolve/main/inference.yml"

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && \
    rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir PyYAML && \
    mkdir -p /models/ocr/det /models/ocr/rec && \
    curl -fSL --retry 5 --retry-delay 2 -o /models/ocr/det/inference.onnx "${DET_MODEL_URL}" && \
    curl -fSL --retry 5 --retry-delay 2 -o /models/ocr/rec/inference.onnx "${REC_MODEL_URL}" && \
    curl -fSL --retry 5 --retry-delay 2 -o /models/ocr/rec/inference.yml "${REC_YML_URL}" && \
    test "$(wc -c < /models/ocr/det/inference.onnx)" -gt 1000000 && \
    test "$(wc -c < /models/ocr/rec/inference.onnx)" -gt 1000000 && \
    # Append trailing space char (PaddleOCR use_space_char=True, class 18709): ppocrv6-onnx-naf only prepends blank.
    python -c "import yaml; chars=yaml.safe_load(open('/models/ocr/rec/inference.yml', encoding='utf-8'))['PostProcess']['character_dict']; assert len(chars)>1000; open('/models/ocr/rec_char_dict.txt','w',encoding='utf-8',newline='\n').writelines(f'{c}\n' for c in [*chars, ' '])" && \
    rm -f /models/ocr/rec/inference.yml

FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MALLOC_ARENA_MAX=2 \
    PORT=8000 \
    LLM_URL="http://llm.railway.internal:8080/v1/chat/completions" \
    OCR_MODEL_DIR="/models/ocr"

RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 libglib2.0-0 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --from=ocr-models /models/ocr /models/ocr
COPY app /app/app

RUN useradd --create-home --shell /usr/sbin/nologin appuser && \
    chown -R appuser:appuser /app /models/ocr
USER appuser

EXPOSE 8000

# Single worker so ONNX weights load once (~600-800 MB total RAM across both services)
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
