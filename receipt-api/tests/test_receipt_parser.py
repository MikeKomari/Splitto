"""Unit & API tests covering Indonesian receipt edge cases."""

from __future__ import annotations

import asyncio
import io
import json
import math

import httpx
import numpy as np
import pytest

from app.llm_client import LLMClientError, LLM_JSON_SCHEMA, SYSTEM_PROMPT, extract_receipt, resolve_llm_url
from app.main import create_app
from app.ocr import ImageDecodeError, decode_image, rotate_boxes
from app.postprocessor import parse_preprocessed_receipt, reconcile_receipt
from app.preprocessor import (
    cluster_boxes_to_lines,
    collapse_two_line_items,
    estimate_skew_angle,
    normalize_idr_money,
    preprocess_ocr_boxes,
    preprocess_ocr_boxes_with_payments,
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
        ("PB 1 10% | B.400", "PB 1 10% | 8400"),
        ("Service | Rp S.500,-", "Service | 5500"),
        ("B.100 Special Coffee | 25.000", "B.100 Special Coffee | 25000"),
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

    # Wrapped 2-line dish names stay whole, while store headers and '+' modifiers are never joined.
    wrapped_lines = [
        "RESTO PADANG BUNGO PADI",
        "Cashier : MAYANG",
        "CABE GARAM CRISPY PORK BELLY",
        "1x @66000 | 66000",
        "CHILLI PINEAPPLE FRIED RICE CRISPY",
        "PORK BELLY",
        "1x @66000 | 66000",
        "+Frango Original Sauce",
        "SMOKED RICE",
        "1x @18000 | 18000",
    ]
    assert collapse_two_line_items(wrapped_lines) == [
        "RESTO PADANG BUNGO PADI",
        "Cashier : MAYANG",
        "CABE GARAM CRISPY PORK BELLY | 1 x 66000 | 66000",
        "CHILLI PINEAPPLE FRIED RICE CRISPY PORK BELLY | 1 x 66000 | 66000",
        "+Frango Original Sauce",
        "SMOKED RICE | 1 x 18000 | 18000",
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

    # Multiple 503 cold wakes succeed up to LLM_MAX_WAKE_RETRIES, while ReadTimeout fails fast without retry.
    wake_calls = 0
    wake_sleeps: list[float] = []

    async def wake_sleep(sec: float) -> None:
        wake_sleeps.append(sec)

    async def wake_handler(request: httpx.Request) -> httpx.Response:
        nonlocal wake_calls
        wake_calls += 1
        if wake_calls <= 3:
            return httpx.Response(503, json={"error": {"message": "Loading model"}})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "items": [{"name": "Tea", "qty": 1, "line_total": 10000}],
                                    "subtotal": 10000,
                                    "discount": 0,
                                    "service_charge": 0,
                                    "pb1": 0,
                                    "grand_total": 10000,
                                }
                            )
                        }
                    }
                ]
            },
        )

    timeout_calls = 0

    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_calls
        timeout_calls += 1
        raise httpx.ReadTimeout("slow")

    async def run_wake_and_timeout() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(wake_handler)) as client:
            res = await extract_receipt("Tea | 10000", llm_url="http://llm/v1/chat/completions", client=client, sleep=wake_sleep)
            assert res["grand_total"] == 10000
        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
            with pytest.raises(LLMClientError):
                await extract_receipt("Tea | 10000", llm_url="http://llm/v1/chat/completions", client=client, sleep=wake_sleep)

    asyncio.run(run_wake_and_timeout())
    assert wake_calls == 4 and wake_sleeps == [1.5, 1.5, 1.5]
    assert timeout_calls == 1


def test_azure_openai_headers_url_expansion_and_vision_fallback() -> None:
    assert (
        resolve_llm_url("https://myres.openai.azure.com", "gpt-4o-mini")
        == "https://myres.openai.azure.com/openai/deployments/gpt-4o-mini/chat/completions?api-version=2025-04-01-preview"
    )
    assert (
        resolve_llm_url("https://myres.openai.azure.com/openai/v1/chat/completions", "gpt-4o-mini")
        == "https://myres.openai.azure.com/openai/v1/chat/completions"
    )

    seen_headers: list[dict[str, str]] = []
    seen_bodies: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        body = json.loads(request.content)
        seen_bodies.append(body)
        # First call simulates a text-only deployment rejecting image_url with HTTP 400 -> auto-downgrade.
        if len(seen_bodies) == 1 and isinstance(body["messages"][1]["content"], list):
            return httpx.Response(400, json={"error": {"message": "image_url not supported"}})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "items": [{"name": "GAO ZI DF", "qty": 5, "line_total": 49995}],
                                    "subtotal": 49995,
                                    "discount": 0,
                                    "service_charge": 2499,
                                    "pb1": 5249,
                                    "grand_total": 57743,
                                }
                            )
                        }
                    }
                ]
            },
        )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await extract_receipt(
                "5 @ | 9999\nGAO ZI DF | 49995",
                llm_url="https://myres.openai.azure.com",
                api_key="az-secret",
                model="gpt-4o-mini",
                image_jpeg=b"\xff\xd8\xffdemo",
                client=client,
            )
            assert res["grand_total"] == 57743
            # Standard OpenAI-compatible host uses Bearer auth.
            res2 = await extract_receipt(
                "GAO ZI DF | 49995",
                llm_url="https://api.openai.com/v1/chat/completions",
                api_key="sk-secret",
                model="gpt-4o-mini",
                client=client,
            )
            assert res2["grand_total"] == 57743
            # GPT-6 / reasoning deployment sends max_completion_tokens + reasoning_effort and omits temperature.
            res3 = await extract_receipt(
                "GAO ZI DF | 49995",
                llm_url="https://myres.cognitiveservices.azure.com",
                api_key="az-secret",
                model="gpt-6-luna",
                client=client,
            )
            assert res3["grand_total"] == 57743

    asyncio.run(run())
    assert seen_headers[0]["api-key"] == "az-secret"
    assert "authorization" not in seen_headers[0]
    assert isinstance(seen_bodies[0]["messages"][1]["content"], list)
    assert seen_bodies[0]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert isinstance(seen_bodies[1]["messages"][1]["content"], str)
    assert seen_headers[2]["authorization"] == "Bearer sk-secret"
    assert seen_headers[3]["api-key"] == "az-secret"
    assert seen_bodies[3]["max_completion_tokens"] == 2048
    assert seen_bodies[3]["reasoning_effort"] == "none"
    assert "temperature" not in seen_bodies[3] and "max_tokens" not in seen_bodies[3]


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

    # Bare '@unit | total' rows (incl. OCR '@' -> '0' misread, multi-qty, leading qty on name, and '+' modifiers)
    bare_at = [
        _box("HALF PERI-PERI CHICKEN", 20, 40, 200),
        _box("089.000", 40, 70, 70),
        _box("89.000", 300, 70, 70),
        _box("+Frango Original Sauce", 40, 100, 180),
        _box("2 SMOKED RICE", 20, 130, 150),
        _box("@18.000", 40, 160, 70),
        _box("36.000", 300, 160, 70),
        _box("PERI SPICED FRIES", 20, 190, 160),
        _box("020.000", 40, 220, 70),
        _box("20.000", 300, 220, 70),
        _box("Subtotal", 20, 255, 80),
        _box("145.000", 300, 255, 70),
        _box("Service (5,00%)", 20, 285, 130),
        _box("7.250", 310, 285, 60),
        _box("PB1(10,00%)", 20, 315, 110),
        _box("15.225", 300, 315, 70),
        _box("TOTAL", 20, 350, 70),
        _box("167.475", 300, 350, 70),
        _box("Paid QRIS", 20, 380, 90),
        _box("167.475", 300, 380, 70),
    ]
    bare_at_res = parse_preprocessed_receipt(preprocess_ocr_boxes(bare_at))
    assert bare_at_res == {
        "items": [
            {"item_id": 1, "item_name": "HALF PERI-PERI CHICKEN", "quantity": 1, "pricePerUnit": 89000},
            {"item_id": 2, "item_name": "SMOKED RICE", "quantity": 2, "pricePerUnit": 18000},
            {"item_id": 3, "item_name": "PERI SPICED FRIES", "quantity": 1, "pricePerUnit": 20000},
        ],
        "subtotals": {
            "add_charges": {"PB1": 15225, "service_charge": 7250},
            "grand_totals": 167475,
            "discount_percentage": None,
        },
    }

    # Curved/bent handheld receipt: top rows tilt ~5.5 deg while bottom rows tilt ~1.5 deg.
    def _curved_box(text: str, x: float, y: float, w: float, ang_deg: float) -> dict:
        rad = math.radians(ang_deg)
        c, s = math.cos(rad), math.sin(rad)
        # Rotate around (x, y) while shifting y along the local slope from left margin x=20.
        y_slope = y + (x - 20.0) * math.tan(rad)
        pts = [
            [x, y_slope],
            [x + w * c, y_slope + w * s],
            [x + w * c - 20.0 * s, y_slope + w * s + 20.0 * c],
            [x - 20.0 * s, y_slope + 20.0 * c],
        ]
        return {"text": text, "box": pts}

    curved = [
        _curved_box("ES KELAPA MUDA", 20, 100, 140, 5.5),
        _curved_box("2x @18.000", 20, 128, 100, 5.5),
        _curved_box("36.000", 360, 128, 70, 5.5),
        _curved_box("TELUR BARENDO", 20, 156, 140, 5.5),
        _curved_box("@25.000", 20, 184, 80, 5.5),
        _curved_box("25.000", 360, 184, 70, 5.5),
        _curved_box("NASI PUTIH", 20, 320, 110, 1.5),
        _curved_box("1x @9.000", 20, 348, 90, 1.5),
        _curved_box("9.000", 360, 348, 60, 1.5),
        _curved_box("Subtotal", 20, 385, 90, 1.5),
        _curved_box("70.000", 360, 385, 70, 1.5),
        _curved_box("Serv 5%", 20, 415, 80, 1.5),
        _curved_box("3.500", 360, 415, 60, 1.5),
        _curved_box("PB 1 10%", 20, 445, 90, 1.5),
        _curved_box("B.350", 360, 445, 60, 1.5),
        _curved_box("4 Total", 20, 480, 80, 1.5),
        _curved_box("81.850", 360, 480, 70, 1.5),
    ]
    curved_res = parse_preprocessed_receipt(preprocess_ocr_boxes(curved))
    assert curved_res == {
        "items": [
            {"item_id": 1, "item_name": "ES KELAPA MUDA", "quantity": 2, "pricePerUnit": 18000},
            {"item_id": 2, "item_name": "TELUR BARENDO", "quantity": 1, "pricePerUnit": 25000},
            {"item_id": 3, "item_name": "NASI PUTIH", "quantity": 1, "pricePerUnit": 9000},
        ],
        "subtotals": {
            "add_charges": {"PB1": 8350, "service_charge": 3500},
            "grand_totals": 81850,
            "discount_percentage": None,
        },
    }

    # Bowed/arched paper (Prio2-style): left column slopes up (-7 deg), right column slopes down (+6 deg),
    # while both sit at the same y and middle qty bulges upward.
    def _local_rot_box(text: str, x: float, y: float, w: float, ang_deg: float) -> dict:
        rad = math.radians(ang_deg)
        c, s = math.cos(rad), math.sin(rad)
        pts = [
            [x, y],
            [x + w * c, y + w * s],
            [x + w * c - 20.0 * s, y + w * s + 20.0 * c],
            [x - 20.0 * s, y + 20.0 * c],
        ]
        return {"text": text, "box": pts}

    arched = [
        _local_rot_box("Sweet Tea/ICE", 255, 135, 130, -7.0),
        _local_rot_box("1", 500, 120, 15, 0.0),
        _local_rot_box("8,000", 635, 135, 65, 6.0),
        _local_rot_box("Mineral Water", 255, 165, 140, -7.0),
        _local_rot_box("2", 500, 150, 15, 0.0),
        _local_rot_box("10,000", 635, 165, 65, 6.0),
        _local_rot_box("Subtotal", 255, 200, 90, -8.0),
        _local_rot_box("18,000", 630, 200, 70, 6.5),
        _local_rot_box("Grand total", 255, 235, 110, -8.0),
        _local_rot_box("18,000", 630, 235, 70, 6.5),
    ]
    arched_res = parse_preprocessed_receipt(preprocess_ocr_boxes(arched))
    assert arched_res is not None
    assert [(i["item_name"], i["quantity"], i["pricePerUnit"]) for i in arched_res["items"]] == [
        ("Sweet Tea/ICE", 1, 8000),
        ("Mineral Water", 2, 5000),
    ]
    assert arched_res["subtotals"]["grand_totals"] == 18000

    # Post-Grand-Total payment lines (both listed TRANSFER/CASH and unlisted bank names like OCBC)
    # must never become fake items, and are returned as optional payments while Change is excluded.
    split_pay_boxes = [
        _box("Nasi Rames", 20, 40, 110),
        _box("1x @18.000", 20, 70, 90),
        _box("18.000", 300, 70, 60),
        _box("Subtotal :", 180, 110, 90),
        _box("18.000", 300, 110, 60),
        _box("Service Charge :", 140, 140, 130),
        _box("900", 320, 140, 40),
        _box("PB1 :", 210, 170, 60),
        _box("1.890", 305, 170, 55),
        _box("Grand Total :", 160, 205, 110),
        _box("20.790", 300, 205, 60),
        _box("TRANSFER :", 170, 240, 100),
        _box("10.000", 300, 240, 60),
        _box("OCBC :", 200, 270, 70),
        _box("15.000", 300, 270, 60),
        _box("Change :", 190, 300, 80),
        _box("4.210", 305, 300, 55),
    ]
    pre_pay, payments = preprocess_ocr_boxes_with_payments(split_pay_boxes)
    pay_res = parse_preprocessed_receipt(pre_pay)
    assert pay_res is not None
    assert [(i["item_name"], i["quantity"], i["pricePerUnit"]) for i in pay_res["items"]] == [("Nasi Rames", 1, 18000)]
    assert pay_res["subtotals"] == {
        "add_charges": {"PB1": 1890, "service_charge": 900},
        "grand_totals": 20790,
        "discount_percentage": None,
    }
    assert payments == [
        {"method": "TRANSFER", "amount": 10000},
        {"method": "OCBC", "amount": 15000},
    ]

    # Gacoan ('x @ 10,000 | 30,000' qty recovery + Grand Total after Pembulatan preferred over Total Bill)
    gacoan_boxes = [
        _box("MIE GACOAN LV 1 (Bks)", 20, 40, 180),
        _box("x @ 10,000", 20, 70, 90),
        _box("30,000", 300, 70, 60),
        _box("Sub Total", 180, 110, 80),
        _box("30,000", 300, 110, 60),
        _box("Pajak 10%", 180, 140, 80),
        _box("3,050", 300, 140, 60),
        _box("Total Bill", 180, 175, 80),
        _box("33,050", 300, 175, 60),
        _box("Pembulatan", 170, 205, 90),
        _box("-50", 320, 205, 40),
        _box("Grand Total", 160, 235, 100),
        _box("33,000", 300, 235, 60),
    ]
    gacoan_res = parse_preprocessed_receipt(preprocess_ocr_boxes(gacoan_boxes))
    assert gacoan_res == {
        "items": [{"item_id": 1, "item_name": "MIE GACOAN LV 1 (Bks)", "quantity": 3, "pricePerUnit": 10000}],
        "subtotals": {
            "add_charges": {"PB1": 3050, "service_charge": 0},
            "grand_totals": 33000,
            "discount_percentage": None,
        },
    }

    # Imperial Kitchen (qty @ / qty 8 above priced items, SC 5%(Rp): service charge, Pay Amount payment)
    imperial_boxes = [
        _box("5 @", 20, 40, 40),
        _box("9,999", 140, 40, 55),
        _box("GAO ZI DF", 40, 70, 110),
        _box("49,995", 300, 70, 60),
        _box("2 8", 20, 100, 40),
        _box("9,999", 140, 100, 55),
        _box("LMP AYM JMR DF", 40, 130, 140),
        _box("19,998", 300, 130, 60),
        _box("Sub Total(Rp):", 120, 170, 120),
        _box("69,993", 300, 170, 60),
        _box("SC 5%(Rp):", 140, 200, 100),
        _box("3,500", 300, 200, 60),
        _box("Pb1 10%(Rp):", 125, 230, 115),
        _box("7,349", 300, 230, 60),
        _box("Total(Rp):", 140, 260, 100),
        _box("80,842", 300, 260, 60),
        _box("Pay Amount :", 120, 295, 115),
        _box("80,842", 300, 295, 60),
    ]
    pre_imp, imp_pay = preprocess_ocr_boxes_with_payments(imperial_boxes)
    imp_res = parse_preprocessed_receipt(pre_imp)
    assert imp_res == {
        "items": [
            {"item_id": 1, "item_name": "GAO ZI DF", "quantity": 5, "pricePerUnit": 9999},
            {"item_id": 2, "item_name": "LMP AYM JMR DF", "quantity": 2, "pricePerUnit": 9999},
        ],
        "subtotals": {
            "add_charges": {"PB1": 7349, "service_charge": 3500},
            "grand_totals": 80842,
            "discount_percentage": None,
        },
    }
    assert imp_pay == [{"method": "Pay Amount", "amount": 80842}]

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
                body = ok.json()
                assert body["subtotals"] == {
                    "add_charges": {"PB1": 7350, "service_charge": 3500},
                    "grand_totals": 80850,
                    "discount_percentage": None,
                }
                assert body["payments"] == [{"method": "QRIS", "amount": 80850}]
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

    # Concurrent /parse-receipt uploads must serialize OCR (max_in_flight == 1) to stay under 512 MiB RAM.
    import threading
    import time

    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()

    def slow_ocr(_: bytes) -> list[dict]:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.08)
        with lock:
            in_flight -= 1
        return boxes

    app_serial = create_app(ocr_fn=slow_ocr, extract_fn=fake_extract)

    async def run_concurrent() -> None:
        async with app_serial.router.lifespan_context(app_serial):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_serial), base_url="http://test"
            ) as client:
                r1, r2 = await asyncio.gather(
                    client.post("/parse-receipt", files={"file": ("a.jpg", b"1", "image/jpeg")}),
                    client.post("/parse-receipt", files={"file": ("b.jpg", b"2", "image/jpeg")}),
                )
                assert r1.status_code == 200 and r2.status_code == 200

    asyncio.run(run_concurrent())
    assert max_in_flight == 1

    # Per-IP fallback rate limit returns 429 on fallback abuse while leaving fast-path scans unlimited.
    app_rl = create_app(ocr_fn=lambda _: unreconciled_boxes, extract_fn=fake_extract, llm_rate_limit=1)

    async def run_rl() -> None:
        async with app_rl.router.lifespan_context(app_rl):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_rl), base_url="http://test") as client:
                r1 = await client.post("/parse-receipt", files={"file": ("a.jpg", b"1", "image/jpeg")})
                r2 = await client.post("/parse-receipt", files={"file": ("b.jpg", b"2", "image/jpeg")})
                assert r1.status_code == 200
                assert r2.status_code == 429

    asyncio.run(run_rl())
