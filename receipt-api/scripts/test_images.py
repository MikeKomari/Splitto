#!/usr/bin/env python3
"""Run expected-output checks against POST /parse-receipt for each image in model/SampleData."""

from __future__ import annotations

import argparse
from collections import Counter
import json
import mimetypes
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[2]
SAMPLE_DIR = ROOT / "model" / "SampleData"

# Ground truth read directly from model/SampleData/*.JPG.
# items: list of (name, qty, unit_price).
EXPECTED = {
    "IMG_0663.JPG": {
        "items": [
            ("Chic BP", 1, 28500),
            ("Gravy Chicken", 1, 30000),
            ("Dori Bites", 2, 22000),
            ("Chic pop pepper", 1, 20000),
            ("Iced Tea", 1, 4000),
            ("SweetIcedTea/hot", 1, 5000),
            ("Oreo Smoothies", 1, 18000),
        ],
        "pb1": 0,
        "service": 0,
        "discount_pct": 10.0,
        "grand_total": 134550,
    },
    "IMG_0665.JPG": {
        "items": [
            ("Katsu & Chick Batubara", 1, 35000),
            ("Chick Grill Batubara", 3, 25000),
            ("Es Teh Tawar", 3, 2000),
        ],
        "pb1": 0,
        "service": 0,
        "discount_pct": None,
        "grand_total": 116000,
    },
    # Two back-to-back CIZ N CHIC receipts on one strip; handwritten combined total = 325.250.
    "IMG_0667.JPG": {
        "items": [
            ("Chic Schnitzel", 1, 31500),
            ("Chic Melted", 7, 30000),
            ("Kentang", 2, 2500),
            ("Hot Chic Moza", 1, 36000),
            ("Chic spicy Mayo", 1, 22000),
            ("Popcorn pepper", 1, 20000),
            ("Ice Tea", 6, 4000),
            ("Sweat Ice Tea", 1, 5000),
        ],
        "pb1": 0,
        "service": 0,
        "discount_pct": 7.99,
        "grand_total": 325250,
    },
    "IMG_0668.JPG": {
        "items": [
            ("MILO ACT-GO 4X180ML", 3, 21600),
            ("MILO ACTIV-GO 180ML", 3, 5900),
            ("ROMA KLPA FRSH 6'S", 3, 9500),
            ("POCARI SWEAT 500ML", 15, 8000),
        ],
        "pb1": 0,
        "service": 0,
        "discount_pct": 5.84,
        "grand_total": 217500,
    },
    "IMG_0669.JPG": {
        "items": [
            ("Pesanan manual", 1, 19000),
            ("Pesanan manual", 1, 5000),
            ("Pesanan manual", 1, 1000),
        ],
        "pb1": 0,
        "service": 0,
        "discount_pct": None,
        "grand_total": 25000,
    },
    # Rotated 90° with thermal-printer glitch "@5.00a0Pesanan manual".
    "IMG_0670.JPG": {
        "items": [
            ("Prasmanan Regular (3 Macam Lauk)", 1, 18000),
            ("Kotak Kertas/Kotak Plastik", 1, 1000),
            ("Pesanan manual", 1, 5000),
            ("Pesanan manual", 1, 1000),
        ],
        "pb1": 0,
        "service": 0,
        "discount_pct": None,
        "grand_total": 25000,
    },
    # Rotated 90°.
    "IMG_0671.JPG": {
        "items": [
            ("Prasmanan Regular (3 Macam Lauk)", 1, 18000),
            ("Kotak Kertas/Kotak Plastik", 1, 1000),
            ("Pesanan manual", 1, 5000),
            ("Pesanan manual", 1, 1000),
        ],
        "pb1": 0,
        "service": 0,
        "discount_pct": None,
        "grand_total": 25000,
    },
    "IMG_0672.JPG": {
        "items": [("MNRL AIR 5L", 3, 15900)],
        "pb1": 0,
        "service": 0,
        "discount_pct": None,
        "grand_total": 47700,
    },
    # Marugame Udon: prices are inclusive of PB1.
    "Prio1.JPG": {
        "items": [
            ("Chicken Katsu Curry Udon", 2, 63000),
            ("Beef Curry Udon", 1, 67000),
            ("Spicy Tori Rice", 1, 63000),
            ("Satsuma Butter", 1, 15000),
            ("Tamago", 1, 16000),
            ("Cold Ocha", 2, 16000),
        ],
        "pb1": 0,
        "service": 0,
        "discount_pct": None,
        "grand_total": 319000,
    },
    # Yang's Braised Chicken: 10% PB1 (58,050) + Rp 50 Pembulatan -> 638,600.
    "Prio2.JPG": {
        "items": [
            ("Paket 1", 2, 119000),
            ("Great Braised Chicken", 1, 45900),
            ("Worthy Enoki", 1, 10000),
            ("Great Braised Chicken", 3, 45900),
            ("Fish cake tofu", 1, 10000),
            ("Great Braised Chicken", 1, 45900),
            ("Rice", 7, 8000),
            ("Yeos Winter Melon", 2, 12000),
            ("Sweet Tea/ICE", 1, 8000),
            ("Mineral Water", 1, 5000),
        ],
        "pb1": 58050,
        "service": 0,
        "discount_pct": None,
        "grand_total": 638600,
    },
    "image.png": {
        "items": [
            ("CABE GARAM CRISPY PORK BELLY", 1, 66000),
            ("CHILLI PINEAPPLE FRIED RICE CRISPY PORK BELLY", 1, 66000),
            ("PAD SEE EW PORK", 1, 62000),
            ("ICE TEA", 2, 15000),
            ("STEAM RICE", 1, 10000),
        ],
        "pb1": 0,
        "service": 23400,
        "discount_pct": None,
        "grand_total": 257400,
    },
    "image2.jpeg": {
        "items": [
            ("HALF PERI-PERI CHICKEN", 1, 89000),
            ("SMOKED RICE", 1, 18000),
            ("PERI SPICED FRIES", 1, 20000),
            ("CREAMY TOMATO FUSILLI", 1, 57000),
            ("HOT TEA", 1, 18000),
        ],
        "pb1": 21210,
        "service": 10100,
        "discount_pct": None,
        "grand_total": 233310,
    },
    "IMG_3409.JPG": {
        "items": [
            ("ES KELAPA MUDA", 2, 18000),
            ("KERUPUK KULIT SIRAM KUAH GULAI", 1, 20000),
            ("TELUR BARENDO (2 TELUR)", 1, 25000),
            ("DENDENG BATOKOK LADO MERAH", 1, 30000),
            ("SAMBAL HIJAU", 1, 8000),
            ("GULAI CINCANG", 1, 35000),
            ("SAYUR KAPAU", 1, 10000),
            ("NASI PUTIH", 2, 9000),
        ],
        "pb1": 18564,
        "service": 3640,
        "discount_pct": None,
        "grand_total": 204204,
    },
    "IMG_3410.JPG": {
        "items": [
            ("Cheezy Freezy M", 1, 25000),
            ("Red Bull M", 1, 25000),
            ("Lemon Tea", 1, 11000),
            ("Cappucinno Frozen", 1, 19000),
        ],
        "pb1": 8400,
        "service": 4000,
        "discount_pct": None,
        "grand_total": 92400,
    },
    "test.png": {
        "items": [
            ("Nasi Rames", 1, 18000),
            ("Ayam Goreng Dada", 1, 31000),
            ("Ayam Pop Santan Dada", 1, 32000),
            ("Tunjang/Urat", 1, 35000),
            ("Telur Dadar", 1, 13000),
            ("Kerupuk Jangek Siram", 1, 14000),
            ("Teh Tawar", 1, 8000),
            ("Mineral Water", 1, 8000),
            ("Dendeng Batokok/Acar", 1, 32000),
            ("Cumi Cabe Ijo", 1, 28000),
        ],
        "pb1": 22995,
        "service": 10950,
        "discount_pct": None,
        "grand_total": 252945,
    },
    # Mie Gacoan: Pajak 10% (31,050) + Pembulatan -45 -> Grand Total 341,500.
    "gacoan.png": {
        "items": [
            ("LUMPIA UDANG (BKS)", 5, 8639),
            ("MIE GACOAN LV 1 (Bks)", 3, 10000),
            ("MIE GACOAN LV 2 (Bks)", 9, 10000),
            ("MIE GACOAN LV 3 (BKS)", 2, 10000),
            ("MIE GACOAN LV 4 (Bks)", 3, 10000),
            ("MIE HOMPIMPA LV 4 (BKS)", 1, 10000),
            ("PANGSIT GORENG (BKS)", 1, 9549),
            ("SIOMAY AYAM (BKS)", 1, 8639),
            ("UDANG KEJU (Bks)", 4, 8639),
            ("UDANG RAMBUTAN (BKS)", 4, 8639),
        ],
        "pb1": 31050,
        "service": 0,
        "discount_pct": None,
        "grand_total": 341500,
    },
    # Imperial Kitchen: qty @ unit printed above priced item, SC 5% + Pb1 10%.
    "imperial.png": {
        "items": [
            ("GAO ZI DF", 5, 9999),
            ("LMP AYM JMR DF", 2, 9999),
            ("ES SALJU COCO JELLY", 1, 8000),
            ("MINERAL WATER", 1, 9900),
            ("CHINESE TEA JASMINE", 1, 9900),
        ],
        "pb1": 10269,
        "service": 4890,
        "discount_pct": None,
        "grand_total": 112952,
    },
}


def post_image(url: str, path: Path, timeout: float) -> dict:
    boundary = uuid.uuid4().hex
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def compare(actual: dict, exp: dict) -> list[str]:
    errs: list[str] = []
    sub = actual.get("subtotals") or {}
    charges = sub.get("add_charges") or {}

    if sub.get("grand_totals") != exp["grand_total"]:
        errs.append(f"grand_totals: got {sub.get('grand_totals')}, expected {exp['grand_total']}")
    if charges.get("PB1") != exp["pb1"]:
        errs.append(f"PB1: got {charges.get('PB1')}, expected {exp['pb1']}")
    if charges.get("service_charge") != exp["service"]:
        errs.append(f"service_charge: got {charges.get('service_charge')}, expected {exp['service']}")

    got_disc = sub.get("discount_percentage")
    exp_disc = exp["discount_pct"]
    if exp_disc is None:
        if got_disc not in (None, 0):
            errs.append(f"discount_percentage: got {got_disc}, expected None")
    elif got_disc is None or abs(float(got_disc) - exp_disc) > 0.1:
        errs.append(f"discount_percentage: got {got_disc}, expected ~{exp_disc}")

    items = actual.get("items") or []
    if any(not str(it.get("item_name", "")).strip() for it in items):
        errs.append("items: contains empty item_name")

    got_pairs = Counter((it.get("quantity"), it.get("pricePerUnit")) for it in items)
    exp_pairs = Counter((qty, price) for _, qty, price in exp["items"])
    if got_pairs != exp_pairs:
        missing = list((exp_pairs - got_pairs).elements())
        extra = list((got_pairs - exp_pairs).elements())
        errs.append(f"items (qty, unitPrice): missing={missing} extra={extra}")
    return errs


def self_test() -> None:
    for name, exp in EXPECTED.items():
        assert (SAMPLE_DIR / name).is_file(), f"Missing sample image: {SAMPLE_DIR / name}"
        items_sum = sum(qty * price for _, qty, price in exp["items"])
        disc = round(items_sum * exp["discount_pct"] / 100) if exp["discount_pct"] else 0
        expected_calc = items_sum - disc + exp["pb1"] + exp["service"]
        # Allow up to Rp 100 for printed rounding (e.g. Prio2 Pembulatan=50) and 2-decimal discount %.
        assert abs(expected_calc - exp["grand_total"]) <= 100, f"{name}: math mismatch {expected_calc} vs {exp['grand_total']}"

    sample = EXPECTED["IMG_0663.JPG"]
    ok_payload = {
        "items": [
            {"item_id": i + 1, "item_name": n, "quantity": q, "pricePerUnit": p}
            for i, (n, q, p) in enumerate(reversed(sample["items"]))
        ],
        "subtotals": {
            "add_charges": {"PB1": 0, "service_charge": 0},
            "grand_totals": 134550,
            "discount_percentage": 10,
        },
    }
    assert compare(ok_payload, sample) == []
    bad_payload = {
        "items": [{"item_id": 1, "item_name": "Chic BP", "quantity": 1, "pricePerUnit": 28500}],
        "subtotals": {
            "add_charges": {"PB1": 1000, "service_charge": 0},
            "grand_totals": 99999,
            "discount_percentage": None,
        },
    }
    errs = compare(bad_payload, sample)
    assert len(errs) == 4, f"Expected 4 errors, got {errs}"
    print(f"self-test ok ({len(EXPECTED)} sample expectations verified)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate receipt-api /parse-receipt against model/SampleData.")
    parser.add_argument("images", nargs="*", help="Optional image filenames (default: all 10 samples)")
    parser.add_argument("--url", default=os.getenv("RECEIPT_API_URL", "http://localhost:8000"), help="Base receipt-api URL")
    parser.add_argument("--timeout", type=float, default=60.0, help="Per-image HTTP timeout in seconds")
    parser.add_argument("--self-test", action="store_true", help="Verify expected table math and checker offline")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return 0

    targets = args.images or list(EXPECTED)
    unknown = [n for n in targets if n not in EXPECTED]
    if unknown:
        print(f"Unknown sample image(s): {', '.join(unknown)}", file=sys.stderr)
        return 2

    endpoint = args.url.rstrip("/") + "/parse-receipt"
    passed = 0
    for name in targets:
        path = SAMPLE_DIR / name
        exp = EXPECTED[name]
        t0 = time.monotonic()
        try:
            actual = post_image(endpoint, path, args.timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            print(f"FAIL  {name:<14}  {time.monotonic() - t0:5.2f}s  HTTP {exc.code}: {detail}")
            continue
        except Exception as exc:
            print(f"FAIL  {name:<14}  {time.monotonic() - t0:5.2f}s  {type(exc).__name__}: {exc}")
            continue

        dt = time.monotonic() - t0
        errs = compare(actual, exp)
        if not errs:
            passed += 1
            print(f"PASS  {name:<14}  {dt:5.2f}s  items={len(actual['items']):<2}  total={actual['subtotals']['grand_totals']}")
            continue

        print(f"FAIL  {name:<14}  {dt:5.2f}s")
        for err in errs:
            print(f"      - {err}")
        got_items = [(it.get("item_name"), it.get("quantity"), it.get("pricePerUnit")) for it in actual.get("items") or []]
        print(f"      got items: {got_items}")

    print(f"\n{passed}/{len(targets)} passed ({endpoint})")
    return 0 if passed == len(targets) else 1


if __name__ == "__main__":
    raise SystemExit(main())
