import { createRequire } from "node:module";
import type * as DodoNext from "@dodopayments/nextjs";

import type { WebhookResult } from "../types.js";

import {
  createDodoNextWebhookHandlerCore,
  type DodoNextWebhookAdapter,
  type DodoNextWebhookAdapterConfig,
  type DodoNextWebhookHandler,
  type DodoNextWebhookPayload,
} from "./nextjs-core.js";
import { restoreVerifiedPaymentFields } from "./verified-payment-payload.js";
import type { DodoWebhookBridgeOptions } from "./webhook-bridge.js";

// The upstream ESM bundle references __dirname and fails under Node. Its CJS
// export works in the Node runtime used by this Next.js route integration.
const require = createRequire(import.meta.url);

export type {
  DodoNextWebhookAdapter,
  DodoNextWebhookAdapterConfig,
  DodoNextWebhookHandler,
  DodoNextWebhookPayload,
};
export type DodoNextWebhookEventHandlers = NonNullable<
  DodoNextWebhookAdapterConfig["eventHandlers"]
>;

export interface DodoNextWebhookOptions extends DodoWebhookBridgeOptions {
  webhookKey: string;
  eventHandlers?: DodoNextWebhookEventHandlers;
  onProcessed?: (result: WebhookResult, payload: DodoNextWebhookPayload) => void | Promise<void>;
  adapter?: DodoNextWebhookAdapter;
}

/** Build a Next.js App Router handler on top of Dodo's official adapter. */
export function createDodoNextWebhookHandler(options: DodoNextWebhookOptions) {
  const { adapter, ...coreOptions } = options;
  const createHandler: DodoNextWebhookAdapter =
    adapter ??
    ((config) => async (request) => {
      // A fresh closure binds these verified bytes to exactly one delivery.
      const signedBody = await request.clone().text();
      // SAFETY: The CommonJS entry exports the same Webhooks function declared by the package's type entry.
      const handler = (require("@dodopayments/nextjs") as typeof DodoNext).Webhooks({
        ...config.eventHandlers,
        webhookKey: config.webhookKey,
        onPayload: (payload) =>
          config.onPayload(payload, restoreVerifiedPaymentFields(payload, signedBody)),
      });
      return handler(request);
    });
  return createDodoNextWebhookHandlerCore({
    ...coreOptions,
    adapter: createHandler,
  });
}
