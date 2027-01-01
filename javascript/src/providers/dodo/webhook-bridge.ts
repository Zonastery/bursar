import type { BillingEventSink } from "../../billing/contracts.js";
import type { ProviderLogger, WebhookResult } from "../types.js";
import type { DodoWebhookEnvelope } from "./client-contract.js";
import { DodoWebhookProcessor } from "./provider.js";

export interface DodoWebhookBridgeOptions {
  /** Resolve the current Bursar billing sink lazily for serverless runtimes. */
  getEventSink: () => BillingEventSink | Promise<BillingEventSink>;
  logger?: ProviderLogger | null;
}

export interface DodoVerifiedWebhookHandler {
  <TData>(payload: DodoWebhookEnvelope<TData>, webhookId?: string): Promise<WebhookResult>;
}

/**
 * Create a framework-neutral callback for official Dodo webhook adapters.
 * The adapter owns verification and validation; Bursar owns lifecycle mapping
 * and idempotent billing ingestion.
 */
export function createDodoWebhookBridge(
  options: DodoWebhookBridgeOptions,
): DodoVerifiedWebhookHandler {
  const lazySink: BillingEventSink = {
    async ingestBillingEvent(event) {
      const sink = await options.getEventSink();
      return sink.ingestBillingEvent(event);
    },
  };
  const processor = new DodoWebhookProcessor({
    eventSink: lazySink,
    logger: options.logger,
  });
  return <TData>(payload: DodoWebhookEnvelope<TData>, webhookId?: string) =>
    processor.handle<TData>(payload, webhookId);
}

/** Ingest the complete verified payload, then notify the caller with the original SDK payload. */
export function createDodoPayloadHandler<TPayload extends DodoWebhookEnvelope<object>>(
  options: DodoWebhookBridgeOptions,
  onProcessed?: (result: WebhookResult, payload: TPayload) => void | Promise<void>,
) {
  const processPayload = createDodoWebhookBridge(options);
  return async (
    payload: TPayload,
    verifiedPayload?: TPayload,
    webhookId?: string,
    verifiedTimestamp?: string,
  ) => {
    const source = verifiedPayload ?? payload;
    const result = await processPayload(
      { ...source, timestamp: verifiedTimestamp ?? source.timestamp },
      webhookId,
    );
    await onProcessed?.(result, payload);
  };
}
