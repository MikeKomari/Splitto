"""Deterministic spatial alignment & Indonesian receipt money preprocessor."""

from __future__ import annotations

import math
import re
import statistics
from typing import Any, Mapping, Sequence

_MIN_WIDE_BOX_LEN = 25.0
_MAX_SKEW_RAD = math.radians(45.0)
_ROW_CLUSTER_RATIO = 0.55
_COL_GAP_RATIO = 1.5

_CURRENCY_PREFIX_RE = re.compile(r"(?i)(?:(?<=^)|(?<=[\s|(\-@xX×]))(?:Rp\.?|IDR\.?)\s*(?=[(\-]?\d)")
_TRAILING_IDR_DASH_RE = re.compile(r"(?<=\d),\s*-(?=\s|$|\||\))")
_TRAILING_ZERO_CENTS_RE = re.compile(r"(?<=\d)(?<!:\d\d)(?:[.,]00)(?=\s|$|\||\)|-)")
_PAREN_NEGATIVE_RE = re.compile(r"-?\(\s*-?([1-9]\d{0,2}(?:[.,]\d{3})+|[1-9]\d{2,})\s*\)")
_TRAILING_MINUS_RE = re.compile(r"(?<![\d.\-:])([1-9]\d{0,2}(?:[.,]\d{3})+|[1-9]\d{2,})-(?=\s|$|\|)")
_THOUSANDS_SEP_RE = re.compile(
    r"(?<![\d.,:])([1-9]\d{0,2}(?:[.,]\d{3})+)(?![\d.,%])(?!(?:[a-wyzA-WYZ]|x(?!\d)))"
)

_QTY_PRICE_LINE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:\|\s*)?[xX×@]\s*(?:\|\s*)?@?\s*(\d+)")
_TRAILING_PRICE_RE = re.compile(r"(?:\|\s*-?\d+(?:\.\d+)?|(?:^|\s)-?\d{3,})\s*$")
_INLINE_PCT_RE = re.compile(r"\s*\(?[+-]?\d+(?:[.,]\d+)?%\)?")

_KEEP_TAX_RE = re.compile(r"(?i)\b(?:DPP|PPN|PB1)\b")
_PAYMENT_NOISE_RE = re.compile(
    r"(?i)^\s*[\-\*\u2022]?\s*(?:"
    r"cash|tunai|bayar|pembayaran|total\s*paid|paid|change|kembali(?:an)?|qris|bca|mandiri|"
    r"go-?pay|ovo|dana|shopee\s*-?pay|debit|credit|"
    r"card\s*no\.?|approval|trace|ref\.?\s*no\.?"
    r")\b"
)

_GLUED_AT_PRICE_RE = re.compile(r"^(\d+\s*[xX×]\s*(?:\|\s*)?@)(\d{1,3}[.,][0-9a-zA-Z]{2,4})([A-Z][A-Za-z ]+)$")
_CANON_ITEM_RE = re.compile(r"^(.+?)\s*\|\s*(\d+(?:\.\d+)?)\s+x\s+(\d+)\s*\|\s*(\d+)\s*$")
_ITEM_NO_TOTAL_RE = re.compile(r"^(.+?)\s*\|\s*(\d+(?:\.\d+)?)\s+x\s+(\d+)\s*$")
_DANGLING_QTY_RE = re.compile(r"^(\d+(?:\.\d+)?)\s+x\s+(\d+)\s*$")
_THREE_NUM_RE = re.compile(r"^(.+?)(?:\s*\|\s*|\s+)(\d{1,2})\s+(\d{3,})\s+(\d{3,})\s*$")
_TABLE_COL_RE = re.compile(r"^(.+?)\s*\|\s*(\d{1,2})\s*\|\s*(\d{3,})\s*$")
_QTY_FIRST_RE = re.compile(r"^(\d{1,2})\s+([A-Za-z].+?)(?:\s*\|\s*|\s+)(\d{3,})\s*$")
_TWO_COL_ITEM_RE = re.compile(r"^([A-Za-z].+?)\s*\|\s*(\d{3,})\s*$")
_NEG_AMOUNT_RE = re.compile(r"^(.*?)\s*(?:\||:)\s*(-\d{3,})\s*$")
_BARE_TOTAL_RE = re.compile(r"^([1-9]\d{3,7})$")

_SUMMARY_LABEL_RE = re.compile(
    r"(?i)\b(?:sub\s*-?\s*total|grand\s*total|total(?:\s+(?:bill|belanja|bayar|tagihan))?|tal\s+item|"
    r"service(?:\s+charge)?|svc|pb\s*1|ppn|pajak|tax|disc(?:ount)?|diskon|potongan|voucher)\b"
)
_SUMMARY_AMOUNT_RE = re.compile(
    r"(?i)^(.*?(?:sub\s*-?\s*total|grand\s*total|total(?:\s+(?:bill|belanja|bayar|tagihan))?|tal\s+item|"
    r"service(?:\s+charge)?|svc|pb\s*1|ppn|pajak|tax|disc(?:ount)?|diskon|potongan).*?)\s*(?:\||:)\s*(-?\d{3,})\s*$"
)
_NON_ITEM_INFO_RE = re.compile(
    r"(?i)\b(?:dpp|harga\s+jual|anda\s+hemat|non\s*tunai|kembalian|enbalian|pembulatan|"
    r"total\s+(?:food|beverage|qty|paid)|inclusive|termasuk|kupon|cashback|purchase|trxid|"
    r"npwp|telp?|sms|wa:|clerk|kasir|cashier|waktu|date|meja|pax|terima\s*kasih|"
    r"download|collect|arigatou|printed|klikindomaret|layanan|kritik|cph|alfa|qris)\b"
)


def estimate_skew_angle(boxes: Sequence[Mapping[str, Any]]) -> float:
    """Median angle (radians) of wide horizontal text boxes (length > 25px)."""
    angles: list[float] = []
    for item in boxes:
        p0, p1, p2, p3 = item["box"]
        dx = ((p1[0] - p0[0]) + (p2[0] - p3[0])) * 0.5
        dy = ((p1[1] - p0[1]) + (p2[1] - p3[1])) * 0.5
        if dx < 0:
            dx, dy = -dx, -dy
        if math.hypot(dx, dy) <= _MIN_WIDE_BOX_LEN:
            continue
        angle = math.atan2(dy, dx)
        if abs(angle) < _MAX_SKEW_RAD:
            angles.append(angle)
    return statistics.median(angles) if angles else 0.0


def cluster_boxes_to_lines(boxes: Sequence[Mapping[str, Any]]) -> list[str]:
    """Deskew coordinates, cluster into Y-rows, sort by xLeft, and insert ' | ' for wide gaps."""
    if not boxes:
        return []

    skew = estimate_skew_angle(boxes)
    cos_a, sin_a = math.cos(-skew), math.sin(-skew)

    aligned: list[tuple[str, float, float, float, float]] = []
    for item in boxes:
        text = str(item.get("text", "")).strip()
        pts = item.get("box")
        if not text or not pts or len(pts) != 4:
            continue
        rot = [(x * cos_a - y * sin_a, x * sin_a + y * cos_a) for x, y in pts]
        xs = [p[0] for p in rot]
        ys = [p[1] for p in rot]
        y_top, y_bot = min(ys), max(ys)
        aligned.append((text, min(xs), max(xs), (y_top + y_bot) * 0.5, max(1.0, y_bot - y_top)))

    if not aligned:
        return []

    med_h = statistics.median(b[4] for b in aligned)
    row_thresh = _ROW_CLUSTER_RATIO * med_h
    gap_thresh = _COL_GAP_RATIO * med_h

    aligned.sort(key=lambda b: (b[3], b[1]))
    rows: list[list[tuple[str, float, float, float, float]]] = []
    for box in aligned:
        if rows and abs(box[3] - sum(b[3] for b in rows[-1]) / len(rows[-1])) <= row_thresh:
            rows[-1].append(box)
        else:
            rows.append([box])

    rows.sort(key=lambda r: sum(b[3] for b in r) / len(r))
    lines: list[str] = []
    for row in rows:
        row.sort(key=lambda b: b[1])
        parts = [row[0][0]]
        for prev, curr in zip(row, row[1:]):
            parts.append((" | " if (curr[1] - prev[2]) > gap_thresh else " ") + curr[0])
        line = re.sub(r"[ \t]{2,}", " ", re.sub(r"\s*\|\s*", " | ", "".join(parts))).strip()
        if line:
            lines.append(line)
    return lines


def normalize_idr_money(line: str) -> str:
    """Normalize IDR/receipt currency formats into plain integers."""
    text = line.replace("\u2212", "-")
    text = _CURRENCY_PREFIX_RE.sub("", text)
    # Strip Indonesian ",-" before trailing-minus check so "70.000,-" stays positive.
    text = _TRAILING_IDR_DASH_RE.sub("", text)
    text = _TRAILING_ZERO_CENTS_RE.sub("", text)
    text = _PAREN_NEGATIVE_RE.sub(r"-\1", text)
    text = _TRAILING_MINUS_RE.sub(r"-\1", text)
    text = _THOUSANDS_SEP_RE.sub(lambda m: m.group(1).replace(".", "").replace(",", ""), text)
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"\s*\|\s*", " | ", text)).strip()


def _is_unpriced_name(line: str) -> bool:
    return bool(re.search(r"[A-Za-z]", line)) and not _TRAILING_PRICE_RE.search(line) and not _QTY_PRICE_LINE_RE.match(line)


def collapse_two_line_items(lines: Sequence[str]) -> list[str]:
    """Collapse 2-line POS items (supports both name-above-price and price-above-name layouts)."""
    cleaned = [line.strip() for line in lines if line and line.strip()]
    # Detect Casio/Sharp price-above-name receipts: first qty-x-price line has no unpriced name above it,
    # but does have an unpriced item name immediately below it.
    price_above_name = False
    for idx, line in enumerate(cleaned):
        if _QTY_PRICE_LINE_RE.match(line):
            can_go_up = idx > 0 and _is_unpriced_name(cleaned[idx - 1])
            can_go_down = idx + 1 < len(cleaned) and _is_unpriced_name(cleaned[idx + 1])
            price_above_name = (not can_go_up) and can_go_down
            break

    out: list[str] = []
    i = 0
    while i < len(cleaned):
        line = cleaned[i]
        is_qty = bool(_QTY_PRICE_LINE_RE.match(line))
        # Canonicalize "1x | @18000 | 18000" / "1× 28500 | 28500" -> "1 x 18000 | 18000" so the 350M LLM sees 3 columns.
        norm_line = _QTY_PRICE_LINE_RE.sub(r"\1 x \2", line, count=1) if is_qty else line
        if price_above_name and is_qty and i + 1 < len(cleaned) and _is_unpriced_name(cleaned[i + 1]):
            out.append(f"{cleaned[i + 1]} | {norm_line}")
            i += 2
        elif not price_above_name and is_qty and out and _is_unpriced_name(out[-1]):
            out[-1] = f"{out[-1]} | {norm_line}"
            i += 1
        else:
            out.append(norm_line)
            i += 1
    return out


def strip_payment_footer_noise(lines: Sequence[str]) -> list[str]:
    """Drop payment/settlement footer lines while always preserving DPP/PPN/PB1 lines."""
    return [
        line
        for raw in lines
        if (line := raw.strip()) and (_KEEP_TAX_RE.search(line) or not _PAYMENT_NOISE_RE.match(line))
    ]


def _strip_inline_percentages(line: str) -> str:
    """Drop inline rate tokens (e.g. '-10.00%', '(10%)') on lines that already end with a Rupiah amount."""
    if "%" not in line or not _TRAILING_PRICE_RE.search(line):
        return line
    cleaned = _INLINE_PCT_RE.sub("", line)
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"(?:\s*\|\s*)+", " | ", cleaned)).strip(" |")


def _repair_glued_at_price(lines: Sequence[str]) -> list[str]:
    """Split thermal-printer glitches where an item name is glued onto an '@' unit price."""
    out: list[str] = []
    i = 0
    while i < len(lines):
        m = _GLUED_AT_PRICE_RE.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        prefix, raw_price, rest = m.groups()
        fixed_price = re.sub(r"[^0-9.,]", "", raw_price.replace("O", "0").replace("o", "0"))
        out.append(f"{prefix}{fixed_price}")
        if i + 1 < len(lines) and re.fullmatch(r"[a-z]{1,4}", lines[i + 1].strip()):
            out.append(rest + lines[i + 1].strip())
            i += 2
        else:
            out.append(rest)
            i += 1
    return out


def _merge_dangling_qty_lines(lines: Sequence[str]) -> list[str]:
    """Merge a dangling '1 x 16000' line into a preceding 'Item | 16000' line."""
    out: list[str] = []
    for line in lines:
        m = _DANGLING_QTY_RE.match(line)
        if m and out:
            q_str, unit = m.group(1), int(m.group(2))
            prev = _TWO_COL_ITEM_RE.match(out[-1])
            if prev and abs(int(prev.group(2)) - round(float(q_str) * unit)) <= 1:
                out[-1] = f"{prev.group(1).strip()} | {q_str} x {unit} | {prev.group(2)}"
                continue
        out.append(line)
    return out


def _canonicalize_for_llm(lines: Sequence[str]) -> list[str]:
    """Normalize diverse POS item layouts into 'Name | qty x unit | total' and drop header/footer noise."""
    tagged: list[tuple[str, str]] = []
    for line in lines:
        if _NON_ITEM_INFO_RE.search(line):
            continue
        if _CANON_ITEM_RE.match(line):
            tagged.append(("item", line))
            continue
        m_no_tot = _ITEM_NO_TOTAL_RE.match(line)
        if m_no_tot and not _SUMMARY_LABEL_RE.search(m_no_tot.group(1)):
            q_str, unit = m_no_tot.group(2), int(m_no_tot.group(3))
            tagged.append(("item", f"{m_no_tot.group(1).strip()} | {q_str} x {unit} | {round(float(q_str) * unit)}"))
            continue
        m3 = _THREE_NUM_RE.match(line)
        if m3 and not _SUMMARY_LABEL_RE.search(m3.group(1)):
            q, u, t = int(m3.group(2)), int(m3.group(3)), int(m3.group(4))
            if 1 <= q <= 99 and u >= 500 and q * u == t:
                tagged.append(("item", f"{m3.group(1).strip()} | {q} x {u} | {t}"))
                continue
        mt = _TABLE_COL_RE.match(line)
        if mt:
            name, q, t = mt.group(1).strip(), int(mt.group(2)), int(mt.group(3))
            if re.search(r"(?i)\btal\s+item\b|\btotal\b", name):
                tagged.append(("summary", f"Total | {t}"))
                continue
            if not _SUMMARY_LABEL_RE.search(name) and 1 <= q <= 99 and t >= 500 and t % q == 0:
                tagged.append(("item", f"{name} | {q} x {t // q} | {t}"))
                continue
        mq = _QTY_FIRST_RE.match(line)
        if mq and not _SUMMARY_LABEL_RE.search(mq.group(2)):
            q, name, t = int(mq.group(1)), mq.group(2).strip(), int(mq.group(3))
            if 1 <= q <= 99 and t >= 500 and t % q == 0:
                tagged.append(("item", f"{name} | {q} x {t // q} | {t}"))
                continue
        mneg = _NEG_AMOUNT_RE.match(line)
        if mneg:
            lbl, amt = mneg.group(1).strip(), mneg.group(2)
            tagged.append(("disc", f"{lbl} | {amt}" if re.fullmatch(r"(?i)pb", lbl) else f"Discount | {amt}"))
            continue
        msum = _SUMMARY_AMOUNT_RE.match(line)
        if msum:
            lbl, amt = msum.group(1).strip(" :"), msum.group(2)
            if re.search(r"(?i)sub\s*-?\s*total", lbl):
                tagged.append(("subtotal", f"Subtotal | {amt}"))
            else:
                tagged.append(("summary", f"{lbl} | {amt}"))
            continue
        m2 = _TWO_COL_ITEM_RE.match(line)
        if m2 and not _SUMMARY_LABEL_RE.search(m2.group(1)):
            name, t = m2.group(1).strip(), int(m2.group(2))
            if t >= 500 and not re.search(r"\d{2}[:/.-]\d{2}", name):
                tagged.append(("item", f"{name} | 1 x {t} | {t}"))
                continue
        mbare = _BARE_TOTAL_RE.match(line)
        if mbare and any(k == "item" for k, _ in tagged):
            tagged.append(("summary", f"Grand Total | {mbare.group(1)}"))

    if not tagged:
        return list(lines)

    # Drop intermediate Subtotal rows when more items follow (e.g., two receipts on one strip).
    last_item = max((i for i, (k, _) in enumerate(tagged) if k == "item"), default=-1)
    items_and_other: list[tuple[str, str]] = [
        (k, txt) for i, (k, txt) in enumerate(tagged) if not (k == "subtotal" and i < last_item)
    ]
    # Place summed Discount after items so the 350M LLM never has to sum interleaved vouchers.
    disc_entries = [txt for k, txt in items_and_other if k == "disc"]
    non_disc = [(k, txt) for k, txt in items_and_other if k != "disc"]
    if not disc_entries:
        return [txt for _, txt in non_disc]

    if len(disc_entries) == 1:
        disc_line = disc_entries[0]
    else:
        total_disc = sum(abs(int(entry.rsplit("|", 1)[1].strip())) for entry in disc_entries)
        disc_line = f"Discount | -{total_disc}"

    out: list[str] = []
    inserted = False
    for k, txt in non_disc:
        if not inserted and k not in ("item", "subtotal"):
            out.append(disc_line)
            inserted = True
        out.append(txt)
    if not inserted:
        out.append(disc_line)
    return out


def preprocess_ocr_boxes(boxes: Sequence[Mapping[str, Any]]) -> str:
    """Transform raw OCR boxes ({text, box}) into clean aligned receipt text."""
    lines = _repair_glued_at_price(cluster_boxes_to_lines(boxes))
    lines = [normalize_idr_money(line) for line in lines]
    lines = _merge_dangling_qty_lines(collapse_two_line_items(lines))
    lines = [_strip_inline_percentages(line) for line in strip_payment_footer_noise(lines)]
    return "\n".join(_canonicalize_for_llm(lines))
