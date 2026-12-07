# Service A: Private llama.cpp inference server (LFM2.5-350M Q4_K_M)
# Deployed on Railway with NO public domain; reached via http://llm.railway.internal:8080

# Stage 1: Fetch GGUF weights at build time (baked into image; no Railway Volumes)
FROM alpine:3.21 AS model-downloader

ARG MODEL_URL="https://huggingface.co/LiquidAI/LFM2.5-350M-GGUF/resolve/main/LFM2.5-350M-Q4_K_M.gguf"

RUN apk add --no-cache curl ca-certificates && \
    mkdir -p /models && \
    curl -fSL --retry 5 --retry-delay 2 -o /models/model.gguf "${MODEL_URL}" && \
    # Sanity-check weight size (> 100 MB) to catch LFS pointer stubs or error pages
    test "$(wc -c < /models/model.gguf)" -gt 100000000

# Stage 2: Official CPU-only llama.cpp server image
FROM ghcr.io/ggml-org/llama.cpp:server

COPY --from=model-downloader /models/model.gguf /models/model.gguf

EXPOSE 8080

# Disable upstream periodic Docker HEALTHCHECK so nothing keeps Railway Serverless awake
HEALTHCHECK NONE

ENTRYPOINT ["/app/llama-server"]

# Bind "::" (dual-stack) for Railway's IPv6 private network; --threads 1 fits Free tier (1 vCPU).
CMD [ \
  "-m", "/models/model.gguf", \
  "--host", "::", \
  "--port", "8080", \
  "--ctx-size", "2048", \
  "--threads", "1", \
  "--parallel", "1" \
]
