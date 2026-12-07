import { describe, expect, it } from "vitest";
import { mapReceiptApiResponse } from "./llmScan";

describe("mapReceiptApiResponse", () => {
  it("maps slim receipt-api contract into ParsedReceipt", () => {
    const r = mapReceiptApiResponse({
      items: [{ item_id: 1, item_name: "Chic BP", quantity: 1, pricePerUnit: 149500 }],
      subtotals: {
        add_charges: { PB1: 0, service_charge: 0 },
        grand_totals: 134550,
        discount_percentage: 10,
      },
    });
    expect(r.items).toEqual([{ name: "Chic BP", quantity: 1, unitPrice: 149500 }]);
    expect(r).toMatchObject({ discount: 14950, total: 134550 });
    expect(r.check.matches).toBe(true);
  });

  it("lets PWA reconciliation flag mismatched totals for manual edit", () => {
    const r = mapReceiptApiResponse({
      items: [{ item_id: 1, item_name: "Iced Latte", quantity: 2, pricePerUnit: 35000 }],
      subtotals: {
        add_charges: { PB1: 7350, service_charge: 3500 },
        grand_totals: 95000,
        discount_percentage: null,
      },
    });
    expect(r).toMatchObject({ service: 3500, tax: 7350, total: 95000 });
    expect(r.check.matches).toBe(false);
  });
});
