import { z } from "zod";

const verifiedPaymentEnvelope = z.object({
  type: z.enum(["payment.failed", "payment.cancelled", "payment.succeeded"]),
  data: z.object({
    payment_id: z.string(),
    charge_type: z.string().nullable().optional(),
    service_periods: z
      .array(z.object({ subscription_id: z.string() }))
      .nullable()
      .optional(),
    subscription_ids: z.array(z.string()).nullable().optional(),
    is_multi_subscription: z.boolean().nullable().optional(),
  }),
});

/** Recover timestamp precision lost when an adapter converts verified JSON to Date. */
export function restoreVerifiedTimestamp(
  payload: { type: string; timestamp: string | Date },
  signedBody: string,
): string | undefined {
  try {
    const signed = z
      .object({ type: z.string(), timestamp: z.string() })
      .safeParse(JSON.parse(signedBody));
    if (!signed.success || signed.data.type !== payload.type) return undefined;
    const instant = Date.parse(signed.data.timestamp);
    const verified =
      payload.timestamp instanceof Date
        ? payload.timestamp.getTime()
        : Date.parse(payload.timestamp);
    return Number.isFinite(instant) && instant === verified ? signed.data.timestamp : undefined;
  } catch {
    return undefined;
  }
}

/** Recover fields stripped by Dodo's framework adapters after its verifier calls onPayload. */
export function restoreVerifiedPaymentFields<T extends { type: string; data: object }>(
  payload: T,
  signedBody: string,
): T {
  let signedValue: unknown;
  try {
    signedValue = JSON.parse(signedBody);
  } catch {
    return payload;
  }
  const signed = verifiedPaymentEnvelope.safeParse(signedValue);
  const verified = verifiedPaymentEnvelope.safeParse(payload);
  if (
    !signed.success ||
    !verified.success ||
    signed.data.type !== verified.data.type ||
    signed.data.data.payment_id !== verified.data.data.payment_id
  )
    return payload;

  return {
    ...payload,
    data: {
      ...payload.data,
      charge_type: signed.data.data.charge_type,
      service_periods: signed.data.data.service_periods,
      subscription_ids: signed.data.data.subscription_ids,
      is_multi_subscription: signed.data.data.is_multi_subscription,
    },
  };
}
