import type { BillingEvent, BillingSubscriptionStatus } from "../../billing/index.js";
import { z } from "zod";
import type { BillingEventSink } from "../../bursar.js";
import type {
  BillingPaymentInfo,
  BillingRefundInfo,
  BillingDisputeInfo,
  BillingSubscriptionInfo,
} from "../../billing/types/index.js";
import type { DodoWebhookEnvelope } from "./client-contract.js";
import { isExternalObject, type ExternalObject, type ExternalValue } from "../../shared/json.js";
import { utcTimestamp } from "../../shared/timestamp.js";
import { type ProviderLogger, normalizeProviderLogger } from "../types.js";
import {
  callBillingEventSink,
  optionalProviderBoolean,
  optionalProviderString,
  requireCurrency,
  requireMinorUnits,
  requireProviderString,
} from "../_shared.js";

// Dodo dispute statuses that indicate the dispute is closed (resolved).
// Maps to the internal "dispute.closed" event type.
const DISPUTE_CLOSED_TYPES = new Set([
  "dispute.won",
  "dispute.lost",
  "dispute.accepted",
  "dispute.cancelled",
  "dispute.expired",
]);
const DISPUTE_OPEN_TYPES = new Set(["dispute.opened", "dispute.challenged"]);
type DodoDateInput = ExternalValue;

const DODO_DATE_ZONE_SUFFIX = /(?:Z|[+-]\d{2}:?\d{2}|GMT(?:[+-]\d{4})?)$/i;
const DODO_ISO_INSTANT =
  /^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})$/i;

const DODO_SUBSCRIPTION_STATUS = new Map<string, BillingSubscriptionStatus>([
  ["pending", "incomplete"],
  ["trialing", "trialing"],
  ["active", "active"],
  ["paused", "paused"],
  ["on_hold", "past_due"],
  ["cancelled", "canceled"],
  ["failed", "past_due"],
  ["expired", "expired"],
]);

function disputeStatus(
  type: string,
): "needs_response" | "under_review" | "won" | "lost" | "closed" {
  switch (type) {
    case "dispute.opened":
      return "needs_response";
    case "dispute.challenged":
      return "under_review";
    case "dispute.won":
      return "won";
    case "dispute.lost":
    case "dispute.accepted":
      return "lost";
    default:
      return "closed";
  }
}

function normalizeInterval(
  value: ExternalValue,
  field: string,
): "day" | "week" | "month" | "year" | undefined {
  if (value === null || value === undefined) return undefined;
  const interval = requireProviderString(value, field).toLowerCase();
  if (interval === "day" || interval === "week" || interval === "month" || interval === "year") {
    return interval;
  }
  throw new TypeError(`${field} must be day, week, month, or year`);
}

/** Dodo sometimes sends dates in JS toString() format (e.g. "Sat Jul 18 2026 05:15:24 GMT+0000..."). Normalize to ISO 8601. */
export function normalizeDate(raw: DodoDateInput): string | null {
  if (!raw) return null;
  if (raw instanceof Date) {
    return Number.isNaN(raw.getTime()) ? null : raw.toISOString();
  }
  const parsedRaw = z.string().safeParse(raw);
  if (!parsedRaw.success) return null;
  const value = parsedRaw.data.trim();
  const dateText = stripDateAnnotation(value);
  if (!DODO_DATE_ZONE_SUFFIX.test(dateText)) return null;
  const instant = DODO_ISO_INSTANT.exec(dateText);
  if (instant) {
    try {
      const fraction = instant[2] ?? "";
      let micros = Number(fraction.slice(0, 6).padEnd(6, "0"));
      const remainder = fraction.slice(6);
      if (
        remainder &&
        (remainder[0]! > "5" ||
          (remainder[0] === "5" && (/[1-9]/.test(remainder.slice(1)) || micros % 2 === 1)))
      )
        micros += 1;
      let second = utcTimestamp(`${instant[1]}${instant[3]}`);
      if (micros === 1_000_000) {
        second = new Date(new Date(second).getTime() + 1_000).toISOString();
        micros = 0;
      }
      const digits = String(micros).padStart(6, "0");
      return `${second.slice(0, 19)}.${micros % 1_000 === 0 ? digits.slice(0, 3) : digits}Z`;
    } catch {
      return null;
    }
  }
  const d = new Date(dateText);
  return Number.isNaN(d.getTime()) ? null : d.toISOString();
}

function stripDateAnnotation(value: string): string {
  if (!value.endsWith(")")) return value;
  const opening = value.lastIndexOf("(");
  if (opening < 0 || value.indexOf(")", opening) !== value.length - 1) return value;
  return value.slice(0, opening).trimEnd();
}

function requireDate(raw: DodoDateInput, field: string): string {
  const normalized = normalizeDate(raw);
  if (!normalized) throw new TypeError(`${field} must be a valid instant`);
  return normalized;
}

function optionalDate(raw: DodoDateInput, field: string): string | null {
  if (raw === null || raw === undefined) return null;
  return requireDate(raw, field);
}

export function dodoBillingEventId<TData>(payload: DodoWebhookEnvelope<TData>): string {
  const data = objectValue(payload.data);
  if (!data) throw new TypeError("Dodo webhook data must be an object");
  const resourceKey = payload.type.startsWith("payment.")
    ? "payment_id"
    : payload.type.startsWith("subscription.")
      ? "subscription_id"
      : payload.type.startsWith("refund.")
        ? "refund_id"
        : payload.type.startsWith("dispute.")
          ? "dispute_id"
          : "id";
  const sourceId = data[resourceKey] ?? data.id;
  const objectId = requireProviderString(sourceId, "Dodo webhook object identifier");
  const occurredAt = dodoExactIdentity(payload.timestamp).idTimestamp;
  const eventId = `dodo:${payload.type}:${objectId}:${occurredAt}`;
  if (eventId.length > 255) throw new RangeError("Dodo webhook event ID exceeds 255 characters");
  return eventId;
}

interface DodoExactIdentity {
  idTimestamp: string;
  version?: 2 | 3;
}

function dodoExactIdentity(raw: DodoDateInput): DodoExactIdentity {
  const normalized = requireDate(raw, "Dodo webhook timestamp");
  if (typeof raw !== "string") return { idTimestamp: normalized };
  const match = DODO_ISO_INSTANT.exec(raw.trim());
  if (!match) return { idTimestamp: normalized };
  const fractionDigits = match[2] ?? "";
  let fractionLength = fractionDigits.length;
  while (fractionLength > 0 && fractionDigits.charCodeAt(fractionLength - 1) === 48) {
    fractionLength -= 1;
  }
  const fraction = fractionDigits.slice(0, fractionLength);
  if (fraction.length <= 6) return { idTimestamp: normalized, version: 3 };
  const second = utcTimestamp(`${match[1]}${match[3]}`);
  return {
    idTimestamp: `${second.slice(0, 19)}.${fraction}Z`,
    version: 2,
  };
}

function objectValue<T>(value: T): (T & ExternalObject) | undefined {
  return isExternalObject(value) ? value : undefined;
}

function optionalObject(value: ExternalValue, field: string): ExternalObject | undefined {
  if (value === null || value === undefined) return undefined;
  return requireObject(value, field);
}

function requireObject(value: ExternalValue, field: string): ExternalObject {
  const object = objectValue(value);
  if (!object) throw new TypeError(`${field} must be an object`);
  return object;
}

function customerFields(data: ExternalObject) {
  const customer = optionalObject(data.customer, "Dodo customer");
  return {
    providerCustomerId:
      optionalProviderString(data.customer_id, "Dodo customer_id") ??
      optionalProviderString(customer?.customer_id, "Dodo customer.customer_id"),
    email: optionalProviderString(customer?.email, "Dodo customer.email") ?? null,
  };
}

function productId(data: ExternalObject): string | undefined {
  const direct = optionalProviderString(data.product_id, "Dodo product_id");
  if (data.product_cart === null || data.product_cart === undefined) return direct;
  if (!Array.isArray(data.product_cart)) {
    throw new TypeError("Dodo product_cart must be an array");
  }
  let product = direct;
  for (const item of data.product_cart) {
    const cartItem = requireObject(item, "Dodo product_cart item");
    const cartProductId = optionalProviderString(
      cartItem.product_id,
      "Dodo product_cart item.product_id",
    );
    if (cartProductId && product && product !== cartProductId)
      throw new TypeError("Dodo payment must identify at most one product");
    product ??= cartProductId;
  }
  return product;
}

function subscriptionRefs(data: ExternalObject, metadata: Record<string, string>) {
  const providerProductId = productId(data);
  if (providerProductId) return { productId: providerProductId };
  if (metadata.checkout_intent_id !== undefined) return undefined;
  const lookupKey = metadata.plan_slug?.trim();
  return lookupKey ? { lookupKey } : undefined;
}

function optionalSubscriptionRefs(data: ExternalObject, metadata: Record<string, string>) {
  const refs = subscriptionRefs(data, metadata);
  return refs ? { refs } : {};
}

function subscriptionId(data: ExternalObject): string {
  return requireProviderString(data.subscription_id, "Dodo subscription.subscription_id");
}

function paymentSubscriptionId(data: ExternalObject): string | undefined {
  if (data.is_multi_subscription === true)
    throw new TypeError("Dodo payment must identify at most one subscription");
  let id = optionalProviderString(data.subscription_id, "Dodo payment.subscription_id");
  if (data.subscription_ids !== undefined) {
    if (!Array.isArray(data.subscription_ids) || data.subscription_ids.length > 1)
      throw new TypeError("Dodo payment must identify at most one subscription");
    const listed = data.subscription_ids[0];
    if (listed !== undefined) {
      const other = optionalProviderString(listed, "Dodo payment.subscription_ids");
      if (id && other !== id) throw new TypeError("Dodo payment subscription IDs conflict");
      id ??= other;
    }
  }
  if (data.service_periods != null && !Array.isArray(data.service_periods))
    throw new TypeError("Dodo payment.service_periods must be an array");
  if (
    !id &&
    (data.is_update_payment_method === true ||
      data.charge_type != null ||
      (Array.isArray(data.service_periods) && data.service_periods.length > 0))
  )
    throw new TypeError("Dodo subscription payment requires a subscription ID");
  return id;
}

function paymentCycle(
  data: ExternalObject,
  subscriptionId: string,
  succeeded: boolean,
): boolean | undefined {
  if (
    data.charge_type === undefined &&
    data.is_update_payment_method === undefined &&
    data.service_periods === undefined
  )
    return undefined;
  return (
    data.is_update_payment_method !== true &&
    (data.charge_type === "new" || data.charge_type === "renewal") &&
    (!succeeded ||
      data.service_periods === undefined ||
      (Array.isArray(data.service_periods) &&
        data.service_periods.some(
          (period) => objectValue(period)?.subscription_id === subscriptionId,
        )))
  );
}

function paymentAmounts(data: ExternalObject) {
  const total = requireMinorUnits(data.total_amount, "Dodo payment.total_amount");
  const tax = requireMinorUnits(data.tax ?? 0, "Dodo payment.tax");
  if (tax > total) throw new TypeError("Dodo payment.tax must not exceed total_amount");
  return {
    amountMinor: total - tax,
    taxMinor: tax,
    currency: requireCurrency(data.currency, "Dodo payment.currency"),
  };
}

interface DodoSubscriptionFields {
  interval?: "day" | "week" | "month" | "year";
  intervalCount?: number;
  periodStart?: string;
  cancelAtPeriodEnd?: boolean;
}

function subscriptionFields(
  data: ExternalObject,
  metadata: Record<string, string>,
): DodoSubscriptionFields {
  const interval =
    normalizeInterval(
      data.payment_frequency_interval,
      "Dodo subscription.payment_frequency_interval",
    ) ??
    normalizeInterval(
      data.subscription_period_interval,
      "Dodo subscription.subscription_period_interval",
    ) ??
    normalizeInterval(metadata.billing_interval, "Dodo metadata.billing_interval");
  const rawIntervalCount =
    data.payment_frequency_count ?? data.subscription_period_count ?? (interval ? 1 : undefined);
  if (rawIntervalCount !== undefined && !interval) {
    throw new TypeError("Dodo subscription interval count requires an interval");
  }
  const intervalCount =
    rawIntervalCount === undefined
      ? undefined
      : requireMinorUnits(rawIntervalCount, "Dodo subscription interval count", true);
  const periodStart = optionalDate(
    data.previous_billing_date,
    "Dodo subscription.previous_billing_date",
  );
  const cancelAtPeriodEnd = optionalProviderBoolean(
    data.cancel_at_next_billing_date,
    "Dodo subscription.cancel_at_next_billing_date",
  );
  const result: DodoSubscriptionFields = {};
  if (interval) result.interval = interval;
  if (intervalCount !== undefined) result.intervalCount = intervalCount;
  if (periodStart) result.periodStart = periodStart;
  if (cancelAtPeriodEnd !== undefined) result.cancelAtPeriodEnd = cancelAtPeriodEnd;
  return result;
}

function subscriptionStatus(
  value: ExternalValue,
  logger: ReturnType<typeof normalizeProviderLogger>,
): BillingSubscriptionStatus | null {
  if (value === null || value === undefined) return null;
  const raw = requireProviderString(value, "Dodo subscription.status");
  const status = DODO_SUBSCRIPTION_STATUS.get(raw);
  if (!status) logger.warn("Unsupported Dodo subscription status", { status: raw });
  return status ?? null;
}

export async function handleDodoBillingEvent<TData>(
  payload: DodoWebhookEnvelope<TData>,
  accountId: string | null,
  metadata: Record<string, string>,
  sink: BillingEventSink,
  logger?: ProviderLogger | null,
  exactRawTimestamp = false,
): Promise<void> {
  const log = normalizeProviderLogger(logger);
  const data = objectValue(payload.data);
  if (!data) throw new TypeError("Dodo webhook data must be an object");
  const type = payload.type;
  const customerInfo = customerFields(data);

  function baseEvent(eventType: BillingEvent["eventType"]): BillingEvent {
    const event: BillingEvent = {
      provider: "dodo",
      eventId: dodoBillingEventId(payload),
      eventType,
      occurredAt: requireDate(payload.timestamp, "Dodo webhook timestamp"),
    };
    const identity = dodoExactIdentity(payload.timestamp);
    if (exactRawTimestamp && identity.version) event.dodoIdentityVersion = identity.version;
    if (accountId) event.accountId = accountId;
    if (customerInfo.providerCustomerId) event.customer = customerInfo;
    if (Object.keys(metadata).length) event.metadata = metadata;
    return event;
  }

  switch (type) {
    case "subscription.active": {
      const subId = subscriptionId(data);

      const refs = subscriptionRefs(data, metadata);
      log.debug("Dodo subscription.active mapped", {
        subscriptionId: subId,
        productId: productId(data),
        planSlug: metadata.plan_slug,
        hasAccountId: Boolean(accountId),
        refs,
      });
      const subscription: BillingSubscriptionInfo = {
        providerSubscriptionId: subId,
        status:
          data.status === null || data.status === undefined
            ? "active"
            : subscriptionStatus(data.status, log),
        periodEnd: optionalDate(data.next_billing_date, "Dodo subscription.next_billing_date"),
        ...subscriptionFields(data, metadata),
      };
      if (refs) subscription.refs = refs;
      await callBillingEventSink(sink, {
        ...baseEvent("subscription.created"),
        subscription,
      });
      return;
    }

    case "subscription.renewed": {
      const subId = subscriptionId(data);

      await callBillingEventSink(sink, {
        ...baseEvent("subscription.renewed"),
        subscription: {
          providerSubscriptionId: subId,
          status: "active",
          periodEnd: optionalDate(data.next_billing_date, "Dodo subscription.next_billing_date"),
          ...subscriptionFields(data, metadata),
          ...optionalSubscriptionRefs(data, metadata),
        },
      });
      return;
    }

    case "subscription.cancelled": {
      const subId = subscriptionId(data);
      await callBillingEventSink(sink, {
        ...baseEvent("subscription.canceled"),
        subscription: {
          providerSubscriptionId: subId,
          status: "canceled",
          ...subscriptionFields(data, metadata),
          ...optionalSubscriptionRefs(data, metadata),
        },
      });
      return;
    }

    case "subscription.expired": {
      const subId = subscriptionId(data);
      await callBillingEventSink(sink, {
        ...baseEvent("subscription.expired"),
        subscription: {
          providerSubscriptionId: subId,
          status: "expired",
          ...subscriptionFields(data, metadata),
          ...optionalSubscriptionRefs(data, metadata),
        },
      });
      return;
    }

    case "subscription.failed": {
      const subId = subscriptionId(data);
      await callBillingEventSink(sink, {
        ...baseEvent("subscription.updated"),
        subscription: {
          providerSubscriptionId: subId,
          status: "past_due",
          ...subscriptionFields(data, metadata),
          ...optionalSubscriptionRefs(data, metadata),
        },
      });
      return;
    }

    case "subscription.on_hold": {
      const subId = subscriptionId(data);
      await callBillingEventSink(sink, {
        ...baseEvent("subscription.updated"),
        subscription: {
          providerSubscriptionId: subId,
          status: "past_due",
          ...subscriptionFields(data, metadata),
          ...optionalSubscriptionRefs(data, metadata),
        },
      });
      return;
    }

    case "subscription.paused": {
      const subId = subscriptionId(data);
      await callBillingEventSink(sink, {
        ...baseEvent("subscription.paused"),
        subscription: {
          providerSubscriptionId: subId,
          status: "paused",
          ...subscriptionFields(data, metadata),
          ...optionalSubscriptionRefs(data, metadata),
        },
      });
      return;
    }

    case "subscription.updated": {
      const subId = subscriptionId(data);
      const periodEnd = optionalDate(data.next_billing_date, "Dodo subscription.next_billing_date");
      const subscription: BillingSubscriptionInfo = {
        providerSubscriptionId: subId,
        status: subscriptionStatus(data.status, log),
        ...subscriptionFields(data, metadata),
        ...optionalSubscriptionRefs(data, metadata),
      };
      if (periodEnd) subscription.periodEnd = periodEnd;
      const event = baseEvent("subscription.updated");
      event.subscription = subscription;
      await callBillingEventSink(sink, event);
      return;
    }

    case "subscription.plan_changed": {
      const subId = subscriptionId(data);
      await callBillingEventSink(sink, {
        ...baseEvent("subscription.plan_changed"),
        subscription: {
          providerSubscriptionId: subId,
          status: "active",
          ...subscriptionFields(data, metadata),
          ...optionalSubscriptionRefs(data, metadata),
        },
      });
      return;
    }

    case "payment.succeeded": {
      const paymentId = requireProviderString(data.payment_id, "Dodo payment.payment_id");
      const subscriptionId = paymentSubscriptionId(data);
      const providerProductId = productId(data);
      const payment: BillingPaymentInfo = {
        providerPaymentId: paymentId,
        ...paymentAmounts(data),
        purpose: subscriptionId ? "subscription" : "credit_topup",
        status: "succeeded",
      };
      if (providerProductId) payment.refs = { productId: providerProductId };

      const event = baseEvent("payment.succeeded");
      if (subscriptionId) {
        event.subscription = {
          providerSubscriptionId: subscriptionId,
          status:
            data.subscription_status === null || data.subscription_status === undefined
              ? "active"
              : subscriptionStatus(data.subscription_status, log),
          periodStart: optionalDate(
            data.previous_billing_date,
            "Dodo payment.previous_billing_date",
          ),
          periodEnd: optionalDate(data.next_billing_date, "Dodo payment.next_billing_date"),
        };
        const cyclePayment = paymentCycle(data, subscriptionId, true);
        if (cyclePayment !== undefined) event.subscription.cyclePayment = cyclePayment;
        if (providerProductId) event.subscription.refs = { productId: providerProductId };
      }
      event.payment = payment;
      await callBillingEventSink(sink, event);
      return;
    }

    case "payment.failed":
    case "payment.cancelled": {
      const subId = paymentSubscriptionId(data);
      const paymentId = requireProviderString(data.payment_id, "Dodo payment.payment_id");
      const providerProductId = productId(data);
      const event = baseEvent("payment.failed");
      if (subId) {
        event.subscription = { providerSubscriptionId: subId };
        const cyclePayment = paymentCycle(data, subId, false);
        if (cyclePayment !== undefined) event.subscription.cyclePayment = cyclePayment;
      }
      event.payment = {
        providerPaymentId: paymentId,
        ...paymentAmounts(data),
        purpose: subId ? "subscription" : "credit_topup",
        status: type === "payment.cancelled" ? "canceled" : "failed",
      };
      if (providerProductId) event.payment.refs = { productId: providerProductId };
      await callBillingEventSink(sink, event);
      return;
    }

    case "refund.succeeded":
    case "refund.failed": {
      const refund: BillingRefundInfo = {
        providerRefundId: requireProviderString(data.refund_id ?? data.id, "Dodo refund.refund_id"),
        providerPaymentId: requireProviderString(data.payment_id, "Dodo refund.payment_id"),
        amountMinor: requireMinorUnits(
          data.refund_amount ?? data.amount,
          "Dodo refund.amount",
          true,
        ),
        currency: requireCurrency(data.currency, "Dodo refund.currency"),
        reason: optionalProviderString(data.reason, "Dodo refund.reason") ?? null,
        status: type === "refund.succeeded" ? "succeeded" : "failed",
      };
      await callBillingEventSink(sink, {
        ...baseEvent(type === "refund.succeeded" ? "refund.created" : "refund.failed"),
        refund,
      });
      return;
    }

    default: {
      if (DISPUTE_OPEN_TYPES.has(type) || DISPUTE_CLOSED_TYPES.has(type)) {
        const dispute: BillingDisputeInfo = {
          providerDisputeId: requireProviderString(
            data.dispute_id ?? data.id,
            "Dodo dispute.dispute_id",
          ),
          providerPaymentId: requireProviderString(data.payment_id, "Dodo dispute.payment_id"),
          status: disputeStatus(type),
          reason: optionalProviderString(data.reason, "Dodo dispute.reason") ?? null,
        };
        const eventType = DISPUTE_CLOSED_TYPES.has(type) ? "dispute.closed" : "dispute.created";
        await callBillingEventSink(sink, {
          ...baseEvent(eventType),
          dispute,
        });
        return;
      }
      log.debug("Unhandled Dodo webhook event type", { type });
    }
  }
}
