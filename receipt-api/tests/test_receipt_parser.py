"""Unit & API tests covering Indonesian receipt edge cases."""

from __future__ import annotations

import asyncio
import io
import json
import math

import httpx
import numpy as np
import pytest

from app.llm_client import LLMClientError, LLM_JSON_SCHEMA, SYSTEM_PROMPT, extract_receipt
from app.main import create_app
from app.ocr import ImageDecodeError, decode_image, rotate_boxes
from app.postprocessor import parse_preprocessed_receipt, reconcile_receipt
from app.preprocessor import (
    cluster_boxes_to_lines,
    collapse_two_line_items,
    estimate_skew_angle,
    normalize_idr_money,
    preprocess_ocr_boxes,
    strip_payment_footer_noise,
)


def _box(text: str, x: float, y: float, w: float, h: float = 20.0, angle_deg: float = 0.0) -> dict:
    pts = [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]
    if angle_deg:
        rad = math.radians(angle_deg)
        c, s = math.cos(rad), math.sin(rad)
        pts = [[px * c - py * s, px * s + py * c] for px, py in pts]
    return {"text": text, "box": pts}


# --- Image decoding ---


def test_decode_image_downscales_and_rejects_invalid() -> None:
    import cv2

    ok, enc = cv2.imencode(".jpg", np.full((1600, 3200, 3), 240, dtype=np.uint8))
    assert ok
    assert decode_image(enc.tobytes()).shape == (800, 1600, 3)

    with pytest.raises(ImageDecodeError):
        decode_image(b"")
    with pytest.raises(ImageDecodeError):
        decode_image(b"not-an-image")


def test_decode_image_applies_exif_orientation() -> None:
    PIL = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    img = PIL.new("RGB", (400, 200), color=(240, 240, 240))
    exif = img.getexif()
    exif[274] = 6  # 90 deg CW -> should decode as 200x400 portrait (height=400, width=200)
    img.save(buf, format="JPEG", exif=exif)
    assert decode_image(buf.getvalue()).shape == (400, 200, 3)


def test_rotate_boxes_transforms_vertical_boxes_to_upright_clockwise() -> None:
    import cv2

    # Vertical text strip in a 100x200 landscape image (H=100, W=200): x in [150..170], y in [10..90]
    vert = np.array([[[150, 10], [170, 10], [170, 90], [150, 90]]], dtype=np.float32)
    ccw = rotate_boxes(vert, (100, 200), cv2.ROTATE_90_COUNTERCLOCKWISE)[0]
    # After 90° CCW into (200x100): x' in [10..90] (wide!), y' in [29..49] (short!), ordered [tl, tr, br, bl]
    assert ccw.tolist() == [[10.0, 29.0], [90.0, 29.0], [90.0, 49.0], [10.0, 49.0]]

    cw = rotate_boxes(vert, (100, 200), cv2.ROTATE_90_CLOCKWISE)[0]
    assert cw.tolist() == [[9.0, 150.0], [89.0, 150.0], [89.0, 170.0], [9.0, 170.0]]

    rot180 = rotate_boxes(vert, (100, 200), cv2.ROTATE_180)[0]
    assert rot180.tolist() == [[29.0, 9.0], [49.0, 9.0], [49.0, 89.0], [29.0, 89.0]]


# --- Spatial deskewing, clustering, IDR money, 2-line POS, footer noise ---


def test_deskew_and_row_clustering_aligns_tilted_receipt() -> None:
    # +8 deg tilt shifts right column (x=350) down ~49px > 36px row spacing without deskewing.
    angle = 8.0
    boxes = [
        _box("Iced Latte", 20, 100, 140, 20, angle),
        _box("Rp 70.000,-", 350, 100, 110, 20, angle),
        _box("Croissant", 20, 136, 120, 20, angle),
        _box("Rp 35.000,-", 350, 136, 110, 20, angle),
        # Short box (<=25px) and vertical stamp should not corrupt skew estimate
        _box("1", 5, 100, 10, 20, 30.0),
        _box("RECEIPT", 480, 50, 120, 18, 88.0),
    ]
    assert math.degrees(estimate_skew_angle(boxes)) == pytest.approx(angle, abs=0.2)
    lines = cluster_boxes_to_lines(boxes[:4])
    assert lines == ["Iced Latte | Rp 70.000,-", "Croissant | Rp 35.000,-"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Iced Latte | 70.000", "Iced Latte | 70000"),
        ("Grand Total | 1.250.000", "Grand Total | 1250000"),
        ("Iced Latte | Rp 70.000,-", "Iced Latte | 70000"),
        ("Iced Latte | Rp. 70.000,-", "Iced Latte | 70000"),
        ("Grand Total | Rp1.250.000,00", "Grand Total | 1250000"),
        ("Grand Total | Rp. 70,000.00", "Grand Total | 70000"),
        ("Discount | (10.000)", "Discount | -10000"),
        ("Discount | 10.000-", "Discount | -10000"),
        ("Member Disc | (Rp 15.000,-)", "Member Disc | -15000"),
        ("Voucher | Rp 10.000,00-", "Voucher | -10000"),
        ("PB1 (10%) | 7.350", "PB1 (10%) | 7350"),
        ("Service Charge 5.5% | 3.500", "Service Charge 5.5% | 3500"),
        ("Date 2026-12-06 14:30.00", "Date 2026-12-06 14:30.00"),
        ("Tel (021) 555-1234", "Tel (021) 555-1234"),
        ("Mineral Water 1.500ml | 12.000", "Mineral Water 1.500ml | 12000"),
        ("Sharp Cheddar Burger | 65.000", "Sharp Cheddar Burger | 65000"),
        ("2 x Rp 35.000 | Rp 70.000,-", "2 x 35000 | 70000"),
    ],
)
def test_idr_money_normalization(raw: str, expected: str) -> None:
    assert normalize_idr_money(raw) == expected


def test_two_line_pos_item_collapse() -> None:
    lines = [
        "Iced Latte",
        "2 x 35000 | 70000",
        "Nasi Goreng Spesial",
        "1 @ 45000 | 45000",
        "Prasmanan Regular",
        "1x | @18000 | 18000",
        "Iced Tea | 15000",
        "2 x 20000 | 40000",  # previous line already has trailing price -> do not collapse
    ]
    assert collapse_two_line_items(lines) == [
        "Iced Latte | 2 x 35000 | 70000",
        "Nasi Goreng Spesial | 1 x 45000 | 45000",
        "Prasmanan Regular | 1 x 18000 | 18000",
        "Iced Tea | 15000",
        "2 x 20000 | 40000",
    ]

    # Reversed Casio/Sharp POS format: qty x unit_price printed ABOVE item name
    reversed_lines = [
        "01 CLERK01 | 000000",
        "1x 28500 | 28500",
        "Chic BP",
        "2x 22000 | 44000",
        "Dori Bites",
        "SUBTOTAL | 72500",
    ]
    assert collapse_two_line_items(reversed_lines) == [
        "01 CLERK01 | 000000",
        "Chic BP | 1 x 28500 | 28500",
        "Dori Bites | 2 x 22000 | 44000",
        "SUBTOTAL | 72500",
    ]


def test_footer_stripping_keeps_tax_and_similarly_named_menu_items() -> None:
    lines = [
        "Cashew Chicken | 55000",
        "Ovomaltine Latte | 38000",
        "DPP | 84545",
        "PPN 11% | 9300",
        "PB1 10% | 9300",
        "Total Bayar | 102300",
        "Cash | 150000",
        "Tunai | 150000",
        "Bayar | 150000",
        "Change | 47700",
        "Kembali | 47700",
        "QRIS | 102300",
        "BCA Debit | 102300",
        "Mandiri | 102300",
        "GoPay | 102300",
        "OVO | 102300",
        "Dana | 102300",
        "ShopeePay | 102300",
        "Debit | 102300",
        "Credit | 102300",
        "Card No: ****1234",
        "Approval: 123456",
        "Trace: 00042",
        "Ref No: 998877",
    ]
    assert strip_payment_footer_noise(lines) == [
        "Cashew Chicken | 55000",
        "Ovomaltine Latte | 38000",
        "DPP | 84545",
        "PPN 11% | 9300",
        "PB1 10% | 9300",
        "Total Bayar | 102300",
    ]
    assert preprocess_ocr_boxes([_box("Pb", 20, 40, 40), _box("-10.00% -14.950", 200, 40, 140)]) == "Pb | -14950"


# --- Constrained JSON extraction & cold-wake retry ---


def test_llm_client_strict_schema_and_cold_wake_retry() -> None:
    captured: list[dict] = []
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        if len(captured) == 1:
            return httpx.Response(503, json={"error": {"message": "Loading model"}})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "items": [{"name": "Iced Latte", "qty": 2, "line_total": 70000}],
                                    "subtotal": 70000,
                                    "discount": 0,
                                    "service_charge": 3500,
                                    "pb1": 7350,
                                    "grand_total": 80850,
                                }
                            )
                        }
                    }
                ]
            },
        )

    async def run() -> dict:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await extract_receipt(
                "Iced Latte | 2 x 35000 | 70000",
                llm_url="http://llm.railway.internal:8080/v1/chat/completions",
                client=client,
                sleep=fake_sleep,
            )

    res = asyncio.run(run())
    assert res["grand_total"] == 80850
    assert len(captured) == 2
    assert sleeps == [1.5]
    body = captured[0]
    assert body["temperature"] == 0
    assert body["max_tokens"] == 1024
    assert body["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["response_format"]["json_schema"]["schema"] == LLM_JSON_SCHEMA


def test_llm_client_does_not_retry_400_and_skips_empty_text() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, text="Bad Request")

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            empty = await extract_receipt("   ", llm_url="http://llm/v1/chat/completions", client=client)
            assert empty["items"] == [] and calls == 0
            with pytest.raises(LLMClientError):
                await extract_receipt("Iced Latte | 35000", llm_url="http://llm/v1/chat/completions", client=client)

    asyncio.run(run())
    assert calls == 1


# --- Reconciliation, tax-inclusive guard, discounts, unit-price fallback ---


def test_reconcile_pb1_and_service_charge_exact_contract() -> None:
    res = reconcile_receipt(
        {
            "items": [{"name": "Iced Latte", "qty": 2, "line_total": 70000}],
            "subtotal": 70000,
            "discount": 0,
            "service_charge": 3500,
            "pb1": 7350,
            "grand_total": 80850,
        }
    )
    assert res == {
        "items": [{"item_id": 1, "item_name": "Iced Latte", "quantity": 2, "pricePerUnit": 35000}],
        "subtotals": {
            "add_charges": {"PB1": 7350, "service_charge": 3500},
            "grand_totals": 80850,
            "discount_percentage": None,
        },
    }


def test_reconcile_tax_inclusive_receipt_zeroes_pb1() -> None:
    res = reconcile_receipt(
        {
            "items": [{"name": "Ramen", "qty": 2, "line_total": 100000}],
            "subtotal": 100000,
            "discount": 0,
            "service_charge": 5000,
            "pb1": 9545,
            "grand_total": 105000,
        }
    )
    assert res["subtotals"] == {
        "add_charges": {"PB1": 0, "service_charge": 5000},
        "grand_totals": 105000,
        "discount_percentage": None,
    }

    # Marugame Udon Prio1.JPG: no printed Subtotal (LLM copied PB1=29000), leaked "8" from "8 items", tax-inclusive
    prio1 = reconcile_receipt(
        {
            "items": [
                {"name": "Chicken Katsu Curry Udon", "qty": 2, "line_total": 126000},
                {"name": "Beef Curry Udon", "qty": 1, "line_total": 67000},
                {"name": "Spicy Tori Rice", "qty": 1, "line_total": 63000},
                {"name": "Satsuma Butter", "qty": 1, "line_total": 15000},
                {"name": "Tamago", "qty": 1, "line_total": 16000},
                {"name": "Cold Ocha", "qty": 2, "line_total": 32000},
            ],
            "subtotal": 29000,
            "discount": 8,
            "service_charge": 0,
            "pb1": 29000,
            "grand_total": 319000,
        }
    )
    assert prio1["subtotals"] == {
        "add_charges": {"PB1": 0, "service_charge": 0},
        "grand_totals": 319000,
        "discount_percentage": None,
    }


def test_reconcile_discount_percentage_and_guards() -> None:
    res = reconcile_receipt(
        {
            "items": [{"name": "Iced Latte", "qty": 2, "line_total": 70000}],
            "subtotal": 70000,
            "discount": -10000,
            "service_charge": 3000,
            "pb1": 6300,
            "grand_total": 69300,
        }
    )
    assert res["subtotals"] == {
        "add_charges": {"PB1": 6300, "service_charge": 3000},
        "grand_totals": 69300,
        "discount_percentage": 14.29,
    }

    # Hallucinated discount ("7" from "Subtotal 7 Product") & duplicate service_charge when subtotal == grand_total
    phantom = reconcile_receipt(
        {
            "items": [
                {"name": "Katsu & Chick Batubara", "qty": 1, "line_total": 35000},
                {"name": "Chick Grill Batubara", "qty": 3, "line_total": 75000},
                {"name": "Es Teh Tawar", "qty": 3, "line_total": 6000},
            ],
            "subtotal": 116000,
            "discount": 7,
            "service_charge": 116000,
            "pb1": 0,
            "grand_total": 116000,
        }
    )
    assert phantom["subtotals"] == {
        "add_charges": {"PB1": 0, "service_charge": 0},
        "grand_totals": 116000,
        "discount_percentage": None,
    }

    # Negative pb1 from Indonesian "Pb -10.00% -14950" (Potongan Belanja) maps to discount_percentage
    pb_disc = reconcile_receipt(
        {
            "items": [{"name": "Chic BP", "qty": 1, "line_total": 149500}],
            "subtotal": 149500,
            "discount": 0,
            "service_charge": 0,
            "pb1": -14950,
            "grand_total": 0,
        }
    )
    assert pb_disc["subtotals"] == {
        "add_charges": {"PB1": 0, "service_charge": 0},
        "grand_totals": 134550,
        "discount_percentage": 10,
    }
    # Duplicate negative pb1 and discount from 350M LLM must not double-count discount
    dup_pb = reconcile_receipt(
        {
            "items": [{"name": "Chic BP", "qty": 1, "line_total": 149500}],
            "subtotal": 149500,
            "discount": -14950,
            "service_charge": 0,
            "pb1": -14950,
            "grand_total": 0,
        }
    )
    assert dup_pb["subtotals"] == {
        "add_charges": {"PB1": 0, "service_charge": 0},
        "grand_totals": 134550,
        "discount_percentage": 10,
    }

    # Summary rows leaked into items by LLM are filtered out
    leaked = reconcile_receipt(
        {
            "items": [
                {"name": "Great Braised Chicken", "qty": 1, "line_total": 45900},
                {"name": "PB1", "qty": 4590, "line_total": 4590},
                {"name": "Grand total", "qty": 50490, "line_total": 50490},
            ],
            "subtotal": 45900,
            "discount": 0,
            "service_charge": 0,
            "pb1": 4590,
            "grand_total": 50490,
        }
    )
    assert [it["item_name"] for it in leaked["items"]] == ["Great Braised Chicken"]


def test_preprocess_and_deterministic_parse_covers_retail_table_and_glitched_layouts() -> None:
    # Indomaret 3-number rows + interleaved vouchers + DPP/PPN footer
    indomaret = [
        _box("KEBON JERUK RAYA 2", 20, 20, 180),
        _box("MILO ACT-GO 4X180ML", 20, 60, 180),
        _box("3 21600", 260, 60, 80),
        _box("64,800", 370, 60, 70),
        _box("VOUCHER :", 260, 90, 90),
        _box("(9,000)", 370, 90, 70),
        _box("POCARI SWEAT 500ML", 20, 120, 180),
        _box("15 8000", 260, 120, 80),
        _box("120,000", 370, 120, 70),
        _box("VOUCHER :", 260, 150, 90),
        _box("(4,500)", 370, 150, 70),
        _box("TOTAL BELANJA :", 220, 185, 130),
        _box("171,300", 370, 185, 70),
        _box("PPN : DPP= 150,000 PPN= 21,300", 20, 220, 280),
    ]
    res = parse_preprocessed_receipt(preprocess_ocr_boxes(indomaret))
    assert res == {
        "items": [
            {"item_id": 1, "item_name": "MILO ACT-GO 4X180ML", "quantity": 3, "pricePerUnit": 21600},
            {"item_id": 2, "item_name": "POCARI SWEAT 500ML", "quantity": 15, "pricePerUnit": 8000},
        ],
        "subtotals": {
            "add_charges": {"PB1": 0, "service_charge": 0},
            "grand_totals": 171300,
            "discount_percentage": 7.31,
        },
    }

    # Glitched '@' unit price with glued next item name + bare Pajak line
    glitched = [
        _box("Fortune Corner", 20, 20, 140),
        _box("Pesanan manual", 20, 60, 140),
        _box("1x", 20, 90, 25),
        _box("@5.00aOPesanan manu", 140, 90, 180),
        _box("al", 20, 120, 25),
        _box("1x", 20, 150, 25),
        _box("@1.000", 140, 150, 70),
        _box("1.000", 300, 150, 60),
        _box("Subtotal", 20, 185, 80),
        _box("6.000", 300, 185, 60),
        _box("Pajak", 20, 215, 60),
        _box("Total", 20, 245, 60),
        _box("6.000", 300, 245, 60),
    ]
    glitched_res = parse_preprocessed_receipt(preprocess_ocr_boxes(glitched))
    assert glitched_res is not None
    assert [(i["item_name"], i["quantity"], i["pricePerUnit"]) for i in glitched_res["items"]] == [
        ("Pesanan manual", 1, 5000),
        ("Pesanan manual", 1, 1000),
    ]
    assert glitched_res["subtotals"]["grand_totals"] == 6000

    # Unreconciled receipt must return None so /parse-receipt falls back to the LLM
    assert parse_preprocessed_receipt("Iced Latte | 1 x 35000 | 35000\nGrand Total | 99000") is None


def test_reconcile_unit_price_disambiguation_and_qty_defaults() -> None:
    # Model output unit price (35000) instead of line_total (70000) for qty=2 while subtotal=95000,
    # and slipped in zero/negative summary rows that must be ignored.
    unit_res = reconcile_receipt(
        {
            "items": [
                {"name": "Iced Latte", "qty": 2, "line_total": 35000},
                {"name": "Croissant", "qty": 0, "line_total": 25000},
                {"name": "SUBTOTAL", "qty": 95000, "line_total": 0},
                {"name": "Promo", "qty": -10, "line_total": -10000},
            ],
            "subtotal": 95000,
            "discount": 0,
            "service_charge": 0,
            "pb1": 0,
            "grand_total": 95000,
        }
    )
    assert unit_res["items"] == [
        {"item_id": 1, "item_name": "Iced Latte", "quantity": 2, "pricePerUnit": 35000},
        {"item_id": 2, "item_name": "Croissant", "quantity": 1, "pricePerUnit": 25000},
    ]
    assert unit_res["subtotals"]["grand_totals"] == 95000

    # Math.round half-up and missing subtotal fallback
    rounded = reconcile_receipt(
        {
            "items": [{"name": "Split Item", "qty": 2, "line_total": 10001}],
            "subtotal": 0,
            "discount": 0,
            "service_charge": 0,
            "pb1": 0,
            "grand_total": 35001,
        }
    )
    assert rounded["items"][0]["pricePerUnit"] == 5001
    assert rounded["subtotals"]["grand_totals"] == 35001


# --- End-to-end POST /parse-receipt API ---


def test_parse_receipt_endpoint_end_to_end_and_errors() -> None:
    boxes = [
        _box("Iced Latte", 20, 40, 120, angle_deg=5.0),
        _box("2 x Rp 35.000", 20, 70, 150, angle_deg=5.0),
        _box("Rp 70.000,-", 340, 70, 120, angle_deg=5.0),
        _box("Service 5%", 20, 110, 110, angle_deg=5.0),
        _box("3.500", 370, 110, 70, angle_deg=5.0),
        _box("PB1 10%", 20, 140, 90, angle_deg=5.0),
        _box("7.350", 370, 140, 70, angle_deg=5.0),
        _box("Grand Total", 20, 175, 130, angle_deg=5.0),
        _box("80.850", 360, 175, 80, angle_deg=5.0),
        _box("QRIS", 20, 210, 60, angle_deg=5.0),
        _box("80.850", 360, 210, 80, angle_deg=5.0),
    ]
    seen_texts: list[str] = []

    async def fake_extract(text: str) -> dict:
        seen_texts.append(text)
        return {
            "items": [{"name": "Iced Latte", "qty": 2, "line_total": 70000}],
            "subtotal": 70000,
            "discount": 0,
            "service_charge": 3500,
            "pb1": 7350,
            "grand_total": 80850,
        }

    # Reconciled structured receipt hits deterministic fast path; messy receipt falls back to LLM.
    unreconciled_boxes = [
        _box("Iced Latte", 20, 40, 120),
        _box("2 x Rp 35.000", 20, 70, 150),
        _box("Rp 70.000,-", 340, 70, 120),
        _box("QRIS", 20, 110, 60),
        _box("80.850", 360, 110, 80),
    ]

    app = create_app(ocr_fn=lambda _: boxes, extract_fn=fake_extract, max_upload_bytes=32)
    app_fallback = create_app(ocr_fn=lambda _: unreconciled_boxes, extract_fn=fake_extract, max_upload_bytes=32)

    async def run() -> None:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.get("/health")).json() == {"status": "ok"}
                assert seen_texts == []  # /health must never ping llm

                ok = await client.post("/parse-receipt", files={"file": ("r.jpg", b"fakejpg", "image/jpeg")})
                assert ok.status_code == 200
                assert ok.json()["subtotals"] == {
                    "add_charges": {"PB1": 7350, "service_charge": 3500},
                    "grand_totals": 80850,
                    "discount_percentage": None,
                }
                assert seen_texts == []  # reconciled deterministically without waking llm

                # Validation guards
                assert (await client.post("/parse-receipt")).status_code == 400
                assert (
                    await client.post("/parse-receipt", files={"file": ("a.pdf", b"%PDF", "application/pdf")})
                ).status_code == 400
                assert (
                    await client.post("/parse-receipt", files={"file": ("big.jpg", b"x" * 64, "image/jpeg")})
                ).status_code == 413

        async with app_fallback.router.lifespan_context(app_fallback):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_fallback), base_url="http://test"
            ) as client:
                fb = await client.post("/parse-receipt", files={"file": ("r.jpg", b"fakejpg", "image/jpeg")})
                assert fb.status_code == 200
                assert "QRIS" not in seen_texts[0]
                assert "Iced Latte | 2 x 35000 | 70000" in seen_texts[0]

    asyncio.run(run())

    # LLM upstream error on fallback -> 502; corrupt image -> 400
    async def fail_llm(_: str) -> dict:
        raise LLMClientError("down")

    app_502 = create_app(ocr_fn=lambda _: unreconciled_boxes, extract_fn=fail_llm)
    app_400 = create_app(ocr_fn=lambda _: (_ for _ in ()).throw(ImageDecodeError("bad")), extract_fn=fake_extract)

    async def run_errors() -> None:
        for test_app, expected in ((app_502, 502), (app_400, 400)):
            async with test_app.router.lifespan_context(test_app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=test_app), base_url="http://test"
                ) as client:
                    r = await client.post("/parse-receipt", files={"image": ("r.jpg", b"123", "image/jpeg")})
                    assert r.status_code == expected

    asyncio.run(run_errors())
