import { createHmac } from "node:crypto";
import { Environment, Paddle } from "@paddle/paddle-node-sdk";
import payloads from "../../../tests/parity/paddle_webhooks.json" with { type: "json" };
import type { BillingEventSink } from "../../src/billing/contracts.js";
import { PaddleProvider } from "../../src/providers/paddle/index.js";
import type { JsonObject } from "../../src/shared/json.js";

export const paddleTopup = payloads.topup;
export const paddlePrice = paddleTopup.data.items[0]!.price;
export const paddleCheckoutUrl = "https://app.example/pay";
export const paddleCycle = { interval: "month", frequency: 1 };
export const paddlePeriod = { starts_at: "2026-02-13T00:00:00Z", ends_at: "2026-03-13T00:00:00Z" };
export const paddleSubscription = {
  id: "sub_01h04vsc0qhwtsbsxh3422wjs4",
  transaction_id: paddleTopup.data.id,
  customer_id: paddleTopup.data.customer_id,
  custom_data: paddleTopup.data.custom_data,
  status: "active",
  billing_cycle: paddleCycle,
  current_billing_period: paddlePeriod,
  items: [
    {
      quantity: 1,
      recurring: true,
      price: { ...paddlePrice, id: "pri_monthly", billing_cycle: paddleCycle },
      product: { id: paddlePrice.product_id, name: "Pro" },
    },
  ],
  currency_code: "USD",
};
const secret = "pdl_ntfset_test_signature_key";

export function makePaddleProvider(eventSink: BillingEventSink, checkoutUrl?: string) {
  const client = new Paddle("test", { environment: Environment.sandbox });
  return new PaddleProvider({
    getClient: () => client,
    eventSink,
    webhookSecret: secret,
    checkoutUrl,
  });
}

export function signedPaddleWebhook(payload: JsonObject, seconds = Math.floor(Date.now() / 1000)) {
  const rawBody = JSON.stringify(payload, null, 2);
  const signature = createHmac("sha256", secret).update(`${seconds}:${rawBody}`).digest("hex");
  return {
    rawBody,
    headers: { "Paddle-Signature": `ts=${seconds};h1=${signature}` },
  };
}
