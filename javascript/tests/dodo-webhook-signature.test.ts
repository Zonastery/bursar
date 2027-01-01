import DodoPayments, { NotFoundError } from "dodopayments";
import { createHmac } from "node:crypto";
import { describe, it, expect, vi, beforeEach } from "vitest";
import type { BillingEventSink } from "../src/billing/contracts.js";
import { assertBillingEvent, type BillingEvent } from "../src/billing/types/index.js";
import type { DodoClient } from "../src/providers/dodo/client-contract.js";
import { DodoProvider } from "../src/providers/dodo/provider.js";
import type { WebhookRequest } from "../src/providers/types.js";
import { DODO_ISO_DATE, dodoEventId } from "./helpers/dodo-fixtures.js";

const ingestBillingEvent = vi
  .fn<BillingEventSink["ingestBillingEvent"]>()
  .mockResolvedValue({ handled: true });
const mockSink: BillingEventSink = { ingestBillingEvent };

const mockLogger = {
  debug: vi.fn(),
  info: vi.fn(),
  warn: vi.fn(),
  error: vi.fn(),
};

const WEBHOOK_KEY = "test_wh_key_12345";
const ACCOUNT_ID = "team-account-1";

function testDodoClient<TClient>(client: TClient): DodoClient {
  // SAFETY: Each webhook fixture implements only the Dodo method exercised by its test.
  return client as DodoClient;
}

function webhookProvider(unwrap: DodoClient["webhooks"]["unwrap"]): DodoProvider {
  const client = testDodoClient({ webhooks: { unwrap } });
  return new DodoProvider({
    getClient: () => client,
    webhookKey: WEBHOOK_KEY,
    eventSink: mockSink,
    logger: mockLogger,
  });
}

function recordedEvent(index = 0): BillingEvent {
  const value: BillingEvent | undefined = ingestBillingEvent.mock.calls[index]?.[0];
  if (value === undefined) throw new Error("Expected a recorded billing event");
  assertBillingEvent(value);
  return value;
}

describe("DodoProvider webhook signature verification", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it.each([new Date("2026-09-01T00:00:00.123Z"), "2026-09-01T00:00:00.123Z"])(
    "recovers an exact verified raw timestamp after adapter decoding %s",
    async (decodedTimestamp) => {
      const data = { subscription_id: "sub_raw_precision", status: "active" };
      const unwrap = vi.fn().mockReturnValue({
        type: "subscription.active",
        data,
        timestamp: decodedTimestamp,
      });
      const provider = webhookProvider(unwrap);
      await provider.handleWebhook({
        rawBody: JSON.stringify({
          type: "subscription.active",
          data,
          timestamp: "2026-09-01T00:00:00.123400123Z",
        }),
        headers: { "webhook-id": "msg_precision" },
      });
      expect(recordedEvent().eventId).toBe("msg_precision");
      expect(recordedEvent().occurredAt).toBe("2026-09-01T00:00:00.123400Z");
    },
  );

  it("keeps distinct signed submicrosecond webhook identities through the official SDK", async () => {
    const secret = Buffer.from("dodo-signed-precision-test");
    const provider = new DodoProvider({
      getClient: () => new DodoPayments({ bearerToken: "test" }),
      webhookKey: `whsec_${secret.toString("base64")}`,
      eventSink: mockSink,
    });
    for (const [index, fraction] of ["123400123", "123400124", "123000000"].entries()) {
      const rawBody = JSON.stringify({
        type: "subscription.updated",
        timestamp: `2026-09-01T00:00:00.${fraction}Z`,
        data: { subscription_id: "sub_signed_precision", status: "active" },
      });
      const id = `msg_${index}`;
      const timestamp = String(Math.floor(Date.now() / 1000));
      const signature = createHmac("sha256", secret)
        .update(`${id}.${timestamp}.${rawBody}`)
        .digest("base64");
      expect(
        (
          await provider.handleWebhook({
            rawBody,
            headers: {
              "webhook-id": id,
              "webhook-timestamp": timestamp,
              "webhook-signature": `v1,${signature}`,
            },
          })
        ).received,
      ).toBe(true);
    }
    expect(recordedEvent(0).eventId).not.toBe(recordedEvent(1).eventId);
    expect([recordedEvent(0).eventId, recordedEvent(1).eventId, recordedEvent(2).eventId]).toEqual([
      "msg_0",
      "msg_1",
      "msg_2",
    ]);
  });

  it("returns received:true when the SDK unwrap succeeds", async () => {
    const unwrap = vi.fn().mockReturnValue({
      type: "subscription.active",
      timestamp: DODO_ISO_DATE,
      data: {
        id: "evt_test_valid",
        subscription_id: "sub_test_valid",
        metadata: { bursar_account_id: ACCOUNT_ID, plan_slug: "monk" },
      },
    });
    const provider = webhookProvider(unwrap);

    const req: WebhookRequest = {
      rawBody: JSON.stringify({
        type: "subscription.active",
        data: { metadata: { bursar_account_id: ACCOUNT_ID } },
      }),
      headers: {
        "content-type": "application/json",
        "x-webhook-signature": "valid_signature_here",
        "webhook-id": "msg_valid",
      },
    };

    const result = await provider.handleWebhook(req);
    expect(result).toEqual({
      received: true,
      retryable: false,
      provider: "dodo",
      eventId: "msg_valid",
      eventType: "subscription.active",
    });
    expect(unwrap).toHaveBeenCalledWith(req.rawBody, {
      headers: req.headers,
      key: WEBHOOK_KEY,
    });
    expect(ingestBillingEvent).toHaveBeenCalledWith(
      expect.objectContaining({ accountId: ACCOUNT_ID }),
    );
  });

  it("rejects a verified payload without webhook-id", async () => {
    const provider = webhookProvider(
      vi.fn().mockReturnValue({
        type: "subscription.active",
        timestamp: DODO_ISO_DATE,
        data: { subscription_id: "sub_missing_header" },
      }),
    );
    await expect(provider.handleWebhook({ rawBody: "{}", headers: {} })).rejects.toThrow(
      /webhook-id/,
    );
    expect(ingestBillingEvent).not.toHaveBeenCalled();
  });

  it("treats the SDK-verified payload as authoritative", async () => {
    const unwrap = vi.fn().mockReturnValue({
      type: "subscription.active",
      timestamp: DODO_ISO_DATE,
      data: {
        id: "evt_signed_extensions",
        subscription_id: "sub_signed_extensions",
        metadata: { userId: ACCOUNT_ID },
      },
    });
    const provider = webhookProvider(unwrap);

    await provider.handleWebhook({
      rawBody: JSON.stringify({
        type: "subscription.active",
        data: {
          metadata: { bursar_account_id: ACCOUNT_ID },
          product_cart: [{ product_id: "pdt_signed_extensions" }],
        },
      }),
      headers: { "webhook-signature": "verified-by-unwrap", "webhook-id": "msg_extensions" },
    });

    const event = recordedEvent();
    expect(event.accountId).toBeUndefined();
    expect(event.subscription?.refs).toBeUndefined();
  });

  it("processes an already verified payload without invoking SDK verification", async () => {
    const unwrap = vi.fn(() => {
      throw new Error("verified payloads must not be unwrapped again");
    });
    const provider = webhookProvider(unwrap);

    const result = await provider.handleVerifiedWebhook({
      type: "subscription.active",
      timestamp: DODO_ISO_DATE,
      data: {
        id: "evt_adapter_verified",
        subscription_id: "sub_adapter_verified",
        metadata: { bursar_account_id: ACCOUNT_ID, plan_slug: "monk" },
      },
    });

    expect(result).toEqual({
      received: true,
      retryable: false,
      provider: "dodo",
      eventId: dodoEventId("subscription.active", "sub_adapter_verified"),
      eventType: "subscription.active",
    });
    expect(unwrap).not.toHaveBeenCalled();
    expect(ingestBillingEvent).toHaveBeenCalled();
  });

  it("returns received:false retryable:false on signature verification failure", async () => {
    const unwrap = vi.fn(() => {
      throw new Error("Invalid signature");
    });
    const provider = webhookProvider(unwrap);

    const req: WebhookRequest = {
      rawBody: JSON.stringify({ type: "subscription.active", data: {} }),
      headers: {
        "content-type": "application/json",
        "x-webhook-signature": "tampered_signature",
      },
    };

    const result = await provider.handleWebhook(req);
    expect(result).toEqual({
      received: false,
      retryable: false,
      provider: "dodo",
      eventId: null,
      eventType: null,
    });
  });

  it("returns non-retryable when the signed payload is malformed", async () => {
    const unwrap = vi.fn(() => {
      throw new SyntaxError("Malformed payload");
    });
    const provider = webhookProvider(unwrap);

    const req: WebhookRequest = {
      rawBody: JSON.stringify({ type: "subscription.active", data: {} }),
      headers: { "content-type": "application/json" },
    };

    const result = await provider.handleWebhook(req);
    expect(result).toEqual({
      received: false,
      retryable: false,
      provider: "dodo",
      eventId: null,
      eventType: null,
    });
  });

  it("leaves metadata-free payment failures for persisted-reference resolution", async () => {
    const unwrap = vi.fn().mockReturnValue({
      type: "payment.failed",
      timestamp: DODO_ISO_DATE,
      data: {
        id: "evt_payment_failed",
        payment_id: "pay_failed",
        total_amount: 500,
        currency: "USD",
        customer: { customer_id: "cus_failed", email: "guest@example.com" },
      },
    });
    const provider = webhookProvider(unwrap);

    const result = await provider.handleWebhook({
      rawBody: JSON.stringify({
        type: "payment.failed",
        data: { payment_id: "pay_failed" },
      }),
      headers: { "webhook-id": "msg_failed" },
    });

    expect(result).toEqual({
      received: true,
      retryable: false,
      provider: "dodo",
      eventId: "msg_failed",
      eventType: "payment.failed",
    });
    const event = ingestBillingEvent.mock.calls[0]?.[0];
    expect(event).toMatchObject({ eventType: "payment.failed" });
    expect(event).not.toHaveProperty("accountId");
  });

  it("retrieves checkout payment status and treats a missing session as expired", async () => {
    const retrieve = vi
      .fn()
      .mockResolvedValueOnce({ payment_status: "requires_customer_action" })
      .mockRejectedValueOnce(new NotFoundError(404, {}, "not found", new Headers()));
    const client = testDodoClient({ checkoutSessions: { retrieve } });
    const provider = new DodoProvider({
      getClient: () => client,
      webhookKey: WEBHOOK_KEY,
      eventSink: mockSink,
    });

    await expect(provider.getCheckoutSessionStatus("cks_1")).resolves.toEqual({
      paymentStatus: "requires_customer_action",
    });
    await expect(provider.getCheckoutSessionStatus("cks_missing")).resolves.toBeNull();
  });
});
