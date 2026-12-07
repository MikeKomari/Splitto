/**
 * Optional AI scan through VITE_RECEIPT_API_URL (/parse-receipt) or our own
 * /api/scan Vercel function. See api/_lib/llmScan.ts.
 */
import { reconcile, type ParsedReceipt } from "./receiptParser";

export type ScanConfig = { llm: boolean; mode: "ocr" | "auto" | "llm" };
const OFF: ScanConfig = { llm: false, mode: "ocr" };

const receiptApiUrl = () => import.meta.env.VITE_RECEIPT_API_URL?.trim().replace(/\/$/, "") || "";

let configPromise: Promise<ScanConfig> | null = null;

/** What the server allows. Anything unexpected means "OCR only". */
export function getScanConfig(): Promise<ScanConfig> {
  if (receiptApiUrl()) {
    return Promise.resolve({ llm: true, mode: import.meta.env.VITE_SCAN_MODE === "auto" ? "auto" : "llm" });
  }
  configPromise ??= fetch("/api/scan", { headers: { accept: "application/json" } })
    .then((r) => (r.ok && r.headers.get("content-type")?.includes("json") ? r.json() : OFF))
    .then((c: ScanConfig) => (c && typeof c.llm === "boolean" ? c : OFF))
    .catch(() => OFF);
  return configPromise;
}

/** Downscale to ≤1600px JPEG: plenty for receipt text, ~5–10× fewer bytes and image tokens. */
async function toDataUrl(file: Blob, maxSide = 1600): Promise<string> {
  const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
  const scale = Math.min(1, maxSide / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(bitmap.width * scale);
  canvas.height = Math.round(bitmap.height * scale);
  canvas.getContext("2d")!.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  bitmap.close();
  return canvas.toDataURL("image/jpeg", 0.85);
}

export class LlmScanError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

type ServerReceipt = Omit<ParsedReceipt, "check">;

type ReceiptApiResponse = {
  items: Array<{ item_id: number; item_name: string; quantity: number; pricePerUnit: number }>;
  subtotals: {
    add_charges?: { PB1?: number; service_charge?: number };
    grand_totals: number;
    discount_percentage?: number | null;
  };
};

export function mapReceiptApiResponse(data: ReceiptApiResponse): ParsedReceipt {
  const items = data.items.map((it) => ({
    name: it.item_name,
    quantity: it.quantity,
    unitPrice: it.pricePerUnit,
  }));
  const itemsSum = items.reduce((sum, it) => sum + it.quantity * it.unitPrice, 0);
  const s = data.subtotals;
  const discPct = s?.discount_percentage ?? 0;
  const discount = discPct > 0 && itemsSum > 0 ? Math.round((itemsSum * discPct) / 100) : undefined;
  return reconcile({
    items,
    service: s?.add_charges?.service_charge || undefined,
    tax: s?.add_charges?.PB1 || undefined,
    discount,
    total: s?.grand_totals || undefined,
    taxInclusive: false,
  });
}

export async function llmScan(file: Blob, signal?: AbortSignal): Promise<ParsedReceipt> {
  const apiUrl = receiptApiUrl();
  if (apiUrl) {
    const form = new FormData();
    form.append("file", file, file instanceof File ? file.name : "receipt.jpg");
    const res = await fetch(`${apiUrl}/parse-receipt`, { method: "POST", body: form, signal });
    const body = (await res.json().catch(() => null)) as (ReceiptApiResponse & { detail?: string }) | null;
    if (!res.ok || !body || !Array.isArray(body.items)) {
      throw new LlmScanError(res.status, body?.detail ?? "Receipt scan failed");
    }
    return mapReceiptApiResponse(body);
  }
  const image = await toDataUrl(file);
  const res = await fetch("/api/scan", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ image }),
    signal,
  });
  const body = (await res.json().catch(() => ({}))) as { receipt?: ServerReceipt; error?: string };
  if (!res.ok || !body.receipt) throw new LlmScanError(res.status, body.error ?? "AI scan failed");
  return reconcile(body.receipt);
}

/** Pick the better of two reads: one that reconciles wins, then the one with more items. */
export function better(a: ParsedReceipt, b: ParsedReceipt) {
  if (a.check.matches !== b.check.matches) return a.check.matches ? a : b;
  return b.items.length > a.items.length ? b : a;
}
