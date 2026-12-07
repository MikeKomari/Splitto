/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** "memory" for the sandboxed preview build. */
  readonly VITE_ROUTER?: string;
  /** Extra extension the OCR model is served with (preview hosts only). */
  readonly VITE_OCR_MODEL_EXT?: string;
  /** Optional Splitto receipt-api base URL (e.g. http://localhost:8000). */
  readonly VITE_RECEIPT_API_URL?: string;
  /** "llm" (default with VITE_RECEIPT_API_URL) or "auto" (on-device OCR first). */
  readonly VITE_SCAN_MODE?: string;
}
