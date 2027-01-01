import { describe, expect, it } from "vitest";
import {
  dodoSubscriptionPriceMatches,
  dodoTopupPriceMatches,
} from "../src/providers/dodo/checkout-price.js";
import type { SubscriptionOffer, TopupOffer } from "../src/config/types.js";
import type DodoPayments from "dodopayments";
import Decimal from "decimal.js";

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

describe("dodoTopupPriceMatches", () => {
  const topup: TopupOffer = {
    type: "topup",
    displayName: "Credits",
    sortOrder: 0,
    providers: {},
    price: { amountMinor: 500, currency: "USD", taxBehavior: "exclusive" },
    creditsPerUnit: new Decimal(1),
    quantity: { minimum: 1, maximum: 5, default: 1 },
    bucket: "credits",
    extendsPrevious: false,
  };
  const fixed = {
    type: "one_time_price",
    price: 500,
    currency: "USD",
    tax_inclusive: false,
  } as const;
  it("accepts matching fixed price and unspecified tax", () => {
    expect(dodoTopupPriceMatches(fixed, topup)).toBe(true);
    expect(
      dodoTopupPriceMatches(
        { ...fixed, tax_inclusive: true },
        { ...topup, price: { ...topup.price, taxBehavior: "unspecified" } },
      ),
    ).toBe(true);
  });
  it.each([
    { price: 501 },
    { currency: "EUR" },
    { discount_bps: 1 },
    { discount: 1 },
    { purchasing_power_parity: true },
    { pay_what_you_want: true },
    { tax_inclusive: true },
  ])("rejects differing fixed price terms %o", (diff) => {
    // SAFETY: Each case overrides fields on the one-time price fixture.
    expect(dodoTopupPriceMatches({ ...fixed, ...diff } as Price, topup)).toBe(false);
  });
});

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
