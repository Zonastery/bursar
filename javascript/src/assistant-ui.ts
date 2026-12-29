"use client";

import { useAdkSessionState } from "@assistant-ui/react-google-adk";
import type { Decimal } from "decimal.js";
import { z } from "zod";
import { pricingDecimal } from "./pricing-decimal.js";

export interface BursarCostOptions {
  unitsPerMajor: string;
  currency?: string;
}

/** Display values for assistant-ui's CostMeter. Shares are fractions of the latest run. */
export interface BursarCost {
  runCost: string;
  sessionCost: string;
  lines: {
    model: string;
    inputTokens: number;
    outputTokens: number;
    cost: string;
    share: number;
  }[];
}

const prefix = "bursar:cost:";
const identifier = z.string().regex(/\S/u);
// Keep the public format in sync with the Bursar ADK plugin's CostReceipt.
const receipt = z.strictObject({
  version: z.literal(1),
  chargeId: identifier,
  invocationId: identifier,
  model: identifier,
  inputTokens: z.int().nonnegative(),
  outputTokens: z.int().nonnegative(),
  credits: z
    .string()
    .regex(/^(?:0|[1-9]\d*)(?:\.\d{1,6})?$/u)
    .transform(pricingDecimal),
});
const displayOptions = z.object({
  unitsPerMajor: z
    .string()
    .regex(/^\d+(?:\.\d+)?$/u)
    .transform(pricingDecimal)
    .refine((amount) => amount.gt(0)),
  currency: z
    .string()
    .regex(/^[a-zA-Z]{3}$/u)
    .default("USD"),
});

interface ModelUsage {
  inputTokens: number;
  outputTokens: number;
  credits: Decimal;
}

/** Read settled calls from the accumulated ADK state of one conversation. */
export function getBursarCost(
  state: Readonly<ReturnType<typeof useAdkSessionState>>,
  options: BursarCostOptions,
): BursarCost | null {
  const display = displayOptions.safeParse(options);
  if (!display.success) return null;

  const runs = new Map<string, Map<string, ModelUsage>>();
  let session = pricingDecimal("0");
  let lastInvocation: string | undefined;
  for (const [key, value] of Object.entries(state)) {
    if (!key.startsWith(prefix)) continue;
    const parsed = receipt.safeParse(value);
    // ADK merges deltas by key. A charge can only occupy its own slot, so
    // replaying a receipt cannot add a second copy to the total.
    if (!parsed.success || key !== prefix + parsed.data.chargeId) continue;
    const { invocationId, model, inputTokens, outputTokens, credits } = parsed.data;
    const models = runs.get(invocationId) ?? new Map<string, ModelUsage>();
    const previous = models.get(model);
    const inputs = (previous?.inputTokens ?? 0) + inputTokens;
    const outputs = (previous?.outputTokens ?? 0) + outputTokens;
    if (!Number.isSafeInteger(inputs) || !Number.isSafeInteger(outputs)) return null;
    models.set(model, {
      inputTokens: inputs,
      outputTokens: outputs,
      credits: previous ? previous.credits.plus(credits) : credits,
    });
    runs.set(invocationId, models);
    lastInvocation = invocationId;
    session = session.plus(credits);
  }

  // A call from an earlier invocation can settle after a later run.
  const latest = identifier.safeParse(state["bursar:latest"]).data ?? lastInvocation;
  const models = latest && runs.get(latest);
  if (!models) return null;

  const { currency, unitsPerMajor } = display.data;
  const money = new Intl.NumberFormat("en-US", {
    style: "currency",
    currency,
    minimumFractionDigits: 3,
    maximumFractionDigits: 6,
  });
  const price = (credits: Decimal) => {
    const amount = credits.div(unitsPerMajor);
    const tiny = amount.gt(0) && amount.lt("0.000001");
    const fixed = tiny ? "0.000001" : amount.toFixed(6);
    // Format the integer with Intl and retain the exact fractional digits
    // even when a large balance would lose precision as a JS number.
    const whole = BigInt(fixed.slice(0, -7));
    const fraction = fixed.slice(-6).replace(/0+$/u, "").padEnd(3, "0");
    const formatted = money
      .formatToParts(whole)
      .map(({ type, value }) => (type === "fraction" ? fraction : value))
      .join("");
    return tiny ? "<" + formatted : formatted;
  };
  const run = [...models.values()].reduce(
    (sum, line) => sum.plus(line.credits),
    pricingDecimal("0"),
  );
  const lines = [...models]
    .sort(([a, left], [b, right]) => right.credits.cmp(left.credits) || a.localeCompare(b, "en-US"))
    .map(([model, usage]) => ({
      model,
      inputTokens: usage.inputTokens,
      outputTokens: usage.outputTokens,
      cost: price(usage.credits),
      share: run.isZero() ? 0 : usage.credits.div(run).toNumber(),
    }));
  return { runCost: price(run), sessionCost: price(session), lines };
}

/** Use inside the AssistantRuntimeProvider for a Google ADK conversation. */
export function useBursarCost(options: BursarCostOptions): BursarCost | null {
  return getBursarCost(useAdkSessionState(), options);
}
