"""Deterministic post-processing & reconciliation into the public API contract."""

from __future__ import annotations

import itertools
import math
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

_NON_ITEM_NAME_RE = re.compile(
    r"(?i)^(?:sub\s*-?\s*total|grand\s*total|net\s*total|total(?:\s+(?:bill|belanja|bayar|paid|item|akhir))?|"
    r"pajak|pb\s*[1il]|pb|ppn|dpp|tax|vat|gst|s\.?c\.?|service(?:\s+charge)?|serv|srv|svc|biaya\s+layanan|pembulatan|rounding|"
    r"disc(?:ount)?|diskon|potongan|voucher|promo|cash|tunai|qris|change|kembali(?:an)?|terima\s*kasih|tarimo\s*kasih)"
    r"(?:\s*\(rp\))?\s*:?$"
)
_PARSED_ITEM_RE = re.compile(r"^(.+?)\s*\|\s*(\d+(?:\.\d+)?)\s+x\s+(\d+)\s*\|\s*(\d+)\s*$")
_PARSED_SUMMARY_RE = re.compile(r"^(.+?)\s*\|\s*(-?\d+)\s*$")


def _round_half_up(value: float) -> int:
    """Match JavaScript Math.round (half toward +Infinity)."""
    if not math.isfinite(value):
        return 0
    if value >= 0:
        return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return int(math.floor(value + 0.5))


def _format_pct(value: float) -> int | float:
    rounded = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(rounded) if rounded == rounded.to_integral_value() else float(rounded)


def _num(val: Any) -> float:
    f = float(val or 0)
    return f if math.isfinite(f) else 0.0


def reconcile_receipt(raw: dict[str, Any]) -> dict[str, Any]:
    """Compute derived receipt fields and reconcile PB1, service charge, discount %, and grand_totals."""
    rows: list[tuple[str, int | float, float]] = []
    for item in raw.get("items") or []:
        name = str(item.get("name", "")).strip()
        lt = _num(item.get("line_total"))
        if not name or lt <= 0 or _NON_ITEM_NAME_RE.match(name):
            continue
        q = _num(item.get("qty"))
        qty: int | float = 1 if q <= 0 else (int(q) if q.is_integer() else round(q, 3))
        rows.append((name, qty, lt))

    extracted_sub = _num(raw.get("subtotal"))
    extracted_grand = _num(raw.get("grand_total"))
    raw_discount = _num(raw.get("discount"))
    raw_service = _num(raw.get("service_charge"))
    raw_pb1 = _num(raw.get("pb1"))
    # Negative pb1 (e.g. Indonesian "Pb" = Potongan Belanja "-14950") is a discount, never tax.
    if raw_pb1 < 0:
        if abs(raw_discount) != abs(raw_pb1):
            raw_discount = abs(raw_discount) + abs(raw_pb1)
        raw_pb1 = 0.0
    # IDR has no sub-Rp 100 discounts; small integers like 7/8 are leaked item counts ("8 items").
    if 0 < abs(raw_discount) < 100:
        raw_discount = 0.0

    # Disambiguate when the 350M model outputs unit price instead of line_total for qty > 1 rows.
    ref_sub = extracted_sub
    if ref_sub <= 0 and extracted_grand > 0 and raw_pb1 == 0 and raw_service == 0 and raw_discount == 0:
        ref_sub = extracted_grand

    sum_line = sum(lt for _, _, lt in rows)
    sum_unit = sum(lt * qty for _, qty, lt in rows)
    tol = max(100.0, ref_sub * 0.005)
    is_unit_price = (
        ref_sub > 0
        and any(qty != 1 for _, qty, _ in rows)
        and abs(sum_unit - ref_sub) <= tol
        and abs(sum_line - ref_sub) > tol
    )

    items: list[dict[str, Any]] = []
    effective_sum = 0.0
    for idx, (name, qty, lt) in enumerate(rows):
        if is_unit_price:
            price_per_unit = _round_half_up(lt)
            effective_sum += lt * qty
        else:
            price_per_unit = _round_half_up(lt / qty)
            effective_sum += lt
        items.append({"item_id": idx + 1, "item_name": name, "quantity": qty, "pricePerUnit": price_per_unit})

    items_sum = _round_half_up(effective_sum)
    subtotal = _round_half_up(extracted_sub) if extracted_sub > 0 else items_sum
    discount_total = _round_half_up(abs(raw_discount))
    service_charge = _round_half_up(max(0.0, raw_service))
    pb1 = _round_half_up(max(0.0, raw_pb1))
    grand_extracted = _round_half_up(max(0.0, extracted_grand))

    # If the LLM misread a partial/wrong subtotal (e.g. PB1=29000 or first half of a 2-receipt strip),
    # trust items_sum when it reconciles closer to grand_total.
    if items_sum > 0 and grand_extracted > 0 and subtotal != items_sum:
        sub_err = abs(max(0, subtotal - discount_total) + service_charge + pb1 - grand_extracted)
        items_err = abs(max(0, items_sum - discount_total) + service_charge + pb1 - grand_extracted)
        if items_err < sub_err and (items_err <= 100 or subtotal < items_sum * 0.5):
            subtotal = items_sum

    # Tax-inclusive guard: avoid double-charging PB1 when item prices already include tax.
    if grand_extracted > 0 and pb1 > 0:
        pad = max(0, subtotal - discount_total)
        if abs(pad + service_charge - grand_extracted) < abs(pad + service_charge + pb1 - grand_extracted):
            pb1 = 0

    # Reconciliation guard: zero hallucinated discount/service/PB1 if dropping them reconciles cleanly to grand_total.
    cur_err = abs(grand_extracted - (max(0, subtotal - discount_total) + service_charge + pb1)) if grand_extracted > 0 else 0
    if cur_err > 0:
        best = (cur_err, 0, discount_total, service_charge, pb1)
        for d, sc, pb in itertools.product((discount_total, 0), (service_charge, 0), (pb1, 0)):
            err = abs(grand_extracted - (max(0, subtotal - d) + sc + pb))
            dropped = (d != discount_total) + (sc != service_charge) + (pb != pb1)
            if (err == 0 or (cur_err > 100 and err <= 100)) and (err, dropped) < best[:2]:
                best = (err, dropped, d, sc, pb)
        _, _, discount_total, service_charge, pb1 = best

    price_after_discount = max(0, subtotal - discount_total)
    discount_pct = _format_pct((discount_total / subtotal) * 100.0) if (discount_total > 0 and subtotal > 0) else None

    grand_totals = grand_extracted if grand_extracted > 0 else price_after_discount + service_charge + pb1

    return {
        "items": items,
        "subtotals": {
            "add_charges": {"PB1": pb1, "service_charge": service_charge},
            "grand_totals": grand_totals,
            "discount_percentage": discount_pct,
        },
    }


def parse_preprocessed_receipt(text: str) -> dict[str, Any] | None:
    """Deterministically parse canonical preprocessed lines; return None if totals do not reconcile."""
    items: list[dict[str, Any]] = []
    subtotal = 0
    discount = 0
    service_charge = 0
    pb1 = 0
    grand_total = 0
    explicit_grand = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_item = _PARSED_ITEM_RE.match(line)
        if m_item:
            name, q_str, _, tot_str = m_item.groups()
            q = float(q_str)
            items.append({"name": name.strip(), "qty": int(q) if q.is_integer() else q, "line_total": int(tot_str)})
            continue
        m_sum = _PARSED_SUMMARY_RE.match(line)
        if not m_sum:
            return None
        lbl, val = m_sum.group(1).strip().lower(), int(m_sum.group(2))
        if val < 0 or re.search(r"\b(?:disc|diskon|potongan|voucher|promo|pb)\b", lbl) and not re.search(r"\bpb\s*[1il]\b", lbl):
            discount += abs(val)
        elif re.search(r"sub\s*-?\s*total", lbl):
            subtotal = val
        elif re.search(r"^\s*s\.?c\.?\b|\b(?:service|svc|serv|srv)\b|biaya\s+layanan", lbl):
            service_charge += max(0, val)
        elif re.search(r"\b(?:pb\s*[1il]|ppn|pajak|tax|vat|gst)\b", lbl):
            pb1 += max(0, val)
        elif re.search(r"(?:grand|net)\s*total", lbl):
            explicit_grand = max(explicit_grand, val)
        elif re.search(r"\btotal\b|tagihan|jumlah\s+bayar", lbl):
            grand_total = max(grand_total, val)
        else:
            return None

    grand_total = explicit_grand or grand_total

    if not items or (subtotal <= 0 and grand_total <= 0):
        return None

    reconciled = reconcile_receipt(
        {
            "items": items,
            "subtotal": subtotal,
            "discount": discount,
            "service_charge": service_charge,
            "pb1": pb1,
            "grand_total": grand_total,
        }
    )
    items_sum = sum(it["quantity"] * it["pricePerUnit"] for it in reconciled["items"])
    charges = reconciled["subtotals"]["add_charges"]
    out_grand = reconciled["subtotals"]["grand_totals"]
    disc_val = round(items_sum * (reconciled["subtotals"]["discount_percentage"] or 0) / 100)
    expected_grand = max(0, items_sum - disc_val) + charges["service_charge"] + charges["PB1"]

    if subtotal > 0 and abs(items_sum - subtotal) > 100:
        return None
    if grand_total > 0 and abs(expected_grand - out_grand) > 100:
        return None
    return reconciled
