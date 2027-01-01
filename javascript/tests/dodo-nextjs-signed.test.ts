import { createHmac } from "node:crypto";
import { createRequire } from "node:module";
import { betterAuth } from "better-auth";
import type * as DodoNext from "@dodopayments/nextjs";
import { NextRequest } from "next/server";
import {
  dodoBetterAuthWebhooks,
  type DodoBetterAuthWebhookPayload,
} from "../src/providers/dodo/better-auth.js";
import type { DodoNextWebhookPayload } from "../src/providers/dodo/nextjs.js";
import type { BillingEvent } from "../src/billing/types/events.js";
import { describe, expect, it, vi } from "vitest";
import { createDodoNextWebhookHandler } from "../src/providers/dodo/nextjs.js";

const secret = Buffer.from("local-test-secret");
const webhookKey = `whsec_${secret.toString("base64")}`;
const require = createRequire(import.meta.url);

function delivery(
  chargeType: string,
  account: string,
  update = false,
  now = new Date().toISOString(),
): NextRequest {
  const body = JSON.stringify({
    business_id: "bus_test",
    type: "payment.failed",
    timestamp: now,
    data: {
      payload_type: "Payment",
      billing: { city: "", country: "US", state: "", street: "", zipcode: "" },
      brand_id: "",
      business_id: "bus_test",
      created_at: now,
      currency: "USD",
      customer: { customer_id: `cus_${account}`, email: "test@example.test", name: "Test" },
      digital_products_delivered: false,
      disputes: [],
      is_update_payment_method: update,
      metadata: { bursar_account_id: account },
      payment_id: `pay_${account}`,
      payment_provider: "dodo",
      refunds: [],
      retry_attempt: 0,
      settlement_amount: 1900,
      settlement_currency: "USD",
      total_amount: 1900,
      tax: 0,
      subscription_id: `sub_${account}`,
      charge_type: chargeType,
    },
  });
  const id = `whmsg_${account}`,
    timestamp = String(Math.floor(Date.now() / 1000));
  const signature = createHmac("sha256", secret)
    .update(`${id}.${timestamp}.${body}`)
    .digest("base64");
  return new NextRequest("http://localhost/webhook", {
    method: "POST",
    body,
    headers: {
      "content-type": "application/json",
      "webhook-id": id,
      "webhook-timestamp": timestamp,
      "webhook-signature": `v1,${signature}`,
    },
  });
}

describe("signed Dodo Next.js ingress", () => {
  it("preserves signed cycle fields per request without changing official callbacks", async () => {
    const events: BillingEvent[] = [];
    const callbacks: DodoNextWebhookPayload[] = [];
    const handler = createDodoNextWebhookHandler({
      webhookKey,
      getEventSink: () => ({
        ingestBillingEvent: async (event) => {
          events.push(event);
          return { handled: true };
        },
      }),
      onProcessed: (_result, payload) => {
        callbacks.push(payload);
      },
    });
    const requests = [
      delivery("renewal", "tenant_a"),
      delivery("plan_change", "tenant_b"),
      delivery("renewal", "tenant_c", true),
    ];
    const officialCallbacks: DodoNextWebhookPayload[] = [];
    // SAFETY: The CommonJS entry exposes the same Webhooks API as the type entry.
    const official = (require("@dodopayments/nextjs") as typeof DodoNext).Webhooks({
      webhookKey,
      onPayload: async (payload) => {
        officialCallbacks.push(payload);
      },
    });
    const [responses, officialResponses] = await Promise.all([
      Promise.all(requests.map((request) => handler(new NextRequest(request.clone())))),
      Promise.all(requests.map((request) => official(new NextRequest(request.clone())))),
    ]);
    expect(responses.map((r) => r.status)).toEqual([200, 200, 200]);
    expect(officialResponses.map((r) => r.status)).toEqual([200, 200, 200]);
    expect(events.map((event) => event.eventId).sort()).toEqual([
      "whmsg_tenant_a",
      "whmsg_tenant_b",
      "whmsg_tenant_c",
    ]);
    expect(
      Object.fromEntries(events.map((e) => [e.accountId, e.subscription?.cyclePayment])),
    ).toEqual({ tenant_a: true, tenant_b: false, tenant_c: false });
    expect(callbacks.map((payload) => JSON.stringify(payload)).sort()).toEqual(
      officialCallbacks.map((payload) => JSON.stringify(payload)).sort(),
    );
  });

  it("passes a retry with the same stable event identity to the existing dedupe sink", async () => {
    const seen = new Set<string>();
    const deliveries: string[] = [];
    const handler = createDodoNextWebhookHandler({
      webhookKey,
      getEventSink: () => ({
        ingestBillingEvent: async (event) => {
          deliveries.push(event.eventId);
          if (seen.has(event.eventId)) return { handled: true, action: "duplicate" };
          seen.add(event.eventId);
          return { handled: true, action: "payment_failed_recorded" };
        },
      }),
    });
    const request = delivery("renewal", "tenant_a");
    expect((await handler(new NextRequest(request.clone()))).status).toBe(200);
    expect((await handler(new NextRequest(request.clone()))).status).toBe(200);
    expect(deliveries).toHaveLength(2);
    expect(deliveries[0]).toBe(deliveries[1]);
    expect(seen.size).toBe(1);
  });

  it("preserves signed microsecond timestamps", async () => {
    const events: BillingEvent[] = [];
    const handler = createDodoNextWebhookHandler({
      webhookKey,
      getEventSink: () => ({
        ingestBillingEvent: async (event) => {
          events.push(event);
          return { handled: true };
        },
      }),
    });
    expect(
      (await handler(delivery("renewal", "precision", false, "2026-07-18T05:15:24.123456Z")))
        .status,
    ).toBe(200);
    expect(events[0]?.occurredAt).toBe("2026-07-18T05:15:24.123456Z");
  });

  it("rejects an invalid signature without ingesting any event", async () => {
    const ingestBillingEvent = vi.fn();
    const handler = createDodoNextWebhookHandler({
      webhookKey,
      getEventSink: () => ({ ingestBillingEvent }),
    });
    const request = delivery("renewal", "tenant_a");
    request.headers.set("webhook-signature", "v1,invalid");
    expect((await handler(request)).status).toBe(401);
    expect(ingestBillingEvent).not.toHaveBeenCalled();
  });
});

describe("signed Dodo Better Auth ingress", () => {
  it("preserves verified fields per delivery and rejects invalid signatures", async () => {
    const events: BillingEvent[] = [];
    const callbacks: DodoBetterAuthWebhookPayload[] = [];
    const plugin = dodoBetterAuthWebhooks({
      webhookKey,
      getEventSink: () => ({
        ingestBillingEvent: async (event) => {
          events.push(event);
          return { handled: true };
        },
      }),
      onProcessed: (_result, payload) => {
        callbacks.push(payload);
      },
    });
    const auth = betterAuth({
      secret: "test-secret-test-secret-test-secret-test-secret",
      baseURL: "http://localhost",
      // SAFETY: The Dodo endpoint factory defines this standalone test route without reading plugin context fields.
      plugins: [{ id: "dodo-test", endpoints: plugin({} as never) }],
    });
    const send = (request: Request) =>
      auth.handler(new Request("http://localhost/api/auth/dodopayments/webhooks", request));
    const responses = await Promise.all([
      send(delivery("renewal", "tenant_a")),
      send(delivery("plan_change", "tenant_b")),
      send(delivery("renewal", "tenant_c", true)),
    ]);
    expect(responses.map((response) => response.status)).toEqual([200, 200, 200]);
    expect(events.map((event) => event.eventId).sort()).toEqual([
      "whmsg_tenant_a",
      "whmsg_tenant_b",
      "whmsg_tenant_c",
    ]);
    expect(
      Object.fromEntries(
        events.map((event) => [event.accountId, event.subscription?.cyclePayment]),
      ),
    ).toEqual({ tenant_a: true, tenant_b: false, tenant_c: false });
    expect(callbacks.every((payload) => !("charge_type" in payload.data))).toBe(true);
    const invalid = delivery("renewal", "tenant_d");
    invalid.headers.set("webhook-signature", "v1,invalid");
    expect((await send(invalid)).status).toBe(400);
    expect(events).toHaveLength(3);
    expect(
      (await send(delivery("renewal", "precision", false, "2026-07-18T05:15:24.123456Z"))).status,
    ).toBe(200);
    expect(events[3]?.occurredAt).toBe("2026-07-18T05:15:24.123456Z");
  });
});
