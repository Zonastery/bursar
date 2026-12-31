import { describe, expect, it } from "vitest";
import { dodoSubscriptionPriceMatches } from "../src/providers/dodo/checkout-price.js";
import type { SubscriptionOffer } from "../src/config/types.js";
import type DodoPayments from "dodopayments";

type Price = Awaited<ReturnType<DodoPayments["products"]["retrieve"]>>["price"];
const price: Price = {
  type: "recurring_price",
  price: 399,
  currency: "USD",
  payment_frequency_count: 1,
  payment_frequency_interval: "Month",
  subscription_period_count: 20,
  subscription_period_interval: "Year",
  tax_inclusive: false,
};
const offer: SubscriptionOffer = {
  type: "subscription",
  plan: "pro",
  displayName: "Pro",
  sortOrder: 0,
  price: { amountMinor: 399, currency: "USD", taxBehavior: "exclusive" },
  billingInterval: { count: 1, unit: "month" },
  providers: {},
};

describe("dodoSubscriptionPriceMatches", () => {
  it("accepts matching prices and honors an explicitly overridden trial", () => {
    expect(dodoSubscriptionPriceMatches(price, offer)).toBe(true);
    expect(
      dodoSubscriptionPriceMatches(
        { ...price, trial_period_days: 30 },
        { ...offer, trial: { count: 1, unit: "week" } },
      ),
    ).toBe(true);
    expect(
      dodoSubscriptionPriceMatches(
        { ...price, tax_inclusive: true },
        { ...offer, price: { ...offer.price, taxBehavior: "unspecified" } },
      ),
    ).toBe(true);
  });

  it.each([
    { price: 1900 },
    { currency: "EUR" },
    { discount_bps: 1 },
    { discount: 1 },
    { purchasing_power_parity: true },
    { tax_inclusive: true },
    { tax_inclusive: null },
    { payment_frequency_count: 2 },
    { payment_frequency_interval: "Year" },
    { trial_period_days: 14 },
    { trial_amount: 100 },
  ])("rejects mismatching product fields: %o", (difference) => {
    // SAFETY: Each case changes a field on a recurring price to exercise a mismatch.
    expect(dodoSubscriptionPriceMatches({ ...price, ...difference } as Price, offer)).toBe(false);
  });

  it("rejects one-time products for subscription offers", () => {
    expect(
      dodoSubscriptionPriceMatches({ type: "one_time_price", price: 399, currency: "USD" }, offer),
    ).toBe(false);
  });

  it("rejects a paid trial even when its duration is overridden", () => {
    expect(
      dodoSubscriptionPriceMatches(
        { ...price, trial_amount: 100 },
        { ...offer, trial: { count: 1, unit: "week" } },
      ),
    ).toBe(false);
  });
});
