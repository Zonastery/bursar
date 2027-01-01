import { createRequire } from "node:module";
import type * as DodoNext from "@dodopayments/nextjs";

import type { WebhookResult } from "../types.js";
import {
  restoreVerifiedPaymentFields,
  restoreVerifiedTimestamp,
} from "./verified-payment-payload.js";
import { createDodoPayloadHandler, type DodoWebhookBridgeOptions } from "./webhook-bridge.js";

// The upstream ESM bundle references __dirname and fails under Node. Its CJS
// export works in the Node runtime used by this Next.js route integration.
const require = createRequire(import.meta.url);

type OfficialWebhooks = typeof DodoNext.Webhooks;
type OfficialWebhookConfig = Parameters<OfficialWebhooks>[0];
type OfficialOnPayload = NonNullable<OfficialWebhookConfig["onPayload"]>;
export type DodoNextWebhookHandler = ReturnType<OfficialWebhooks>;
export type DodoNextWebhookPayload = Parameters<OfficialOnPayload>[0];

export interface DodoNextWebhookAdapterConfig {
  webhookKey: string;
  eventHandlers?: Omit<OfficialWebhookConfig, "webhookKey" | "onPayload">;
  onPayload(
    payload: DodoNextWebhookPayload,
    verifiedPayload?: DodoNextWebhookPayload,
    webhookId?: string,
    verifiedTimestamp?: string,
  ): Promise<void>;
}

export type DodoNextWebhookAdapter = (
  config: DodoNextWebhookAdapterConfig,
) => DodoNextWebhookHandler;

export type DodoNextWebhookEventHandlers = NonNullable<
  DodoNextWebhookAdapterConfig["eventHandlers"]
>;

export interface DodoNextWebhookOptions extends DodoWebhookBridgeOptions {
  webhookKey: string;
  eventHandlers?: DodoNextWebhookEventHandlers;
  onProcessed?: (result: WebhookResult, payload: DodoNextWebhookPayload) => void | Promise<void>;
  adapter?: DodoNextWebhookAdapter;
}

const defaultAdapter: DodoNextWebhookAdapter = (config) => async (request) => {
  // A fresh closure binds these verified bytes to exactly one delivery.
  const signedBody = await request.clone().text();
  // SAFETY: The CommonJS entry exports the same Webhooks function declared by the package's type entry.
  const handler = (require("@dodopayments/nextjs") as typeof DodoNext).Webhooks({
    ...config.eventHandlers,
    webhookKey: config.webhookKey,
    onPayload: (payload) =>
      config.onPayload(
        payload,
        restoreVerifiedPaymentFields(payload, signedBody),
        request.headers.get("webhook-id") ?? undefined,
        restoreVerifiedTimestamp(payload, signedBody),
      ),
  });
  return handler(request);
};

/** Build a Next.js App Router handler on top of Dodo's official adapter. */
export function createDodoNextWebhookHandler(options: DodoNextWebhookOptions) {
  const { adapter = defaultAdapter, webhookKey, eventHandlers, onProcessed, ...bridge } = options;
  return adapter({
    webhookKey,
    eventHandlers,
    onPayload: createDodoPayloadHandler(bridge, onProcessed),
  });
}
