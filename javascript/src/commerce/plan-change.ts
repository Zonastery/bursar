import type {
  ParsedBursarConfig,
  SubscriptionChangePolicy,
  SubscriptionOffer,
} from "../config/types.js";
import { CommerceResourceNotFoundError, MissingPlanChangePolicyError } from "./errors.js";
import type { PlanChangeClassification } from "./types.js";

function normalizeInterval(
  value: string | null | undefined,
): "day" | "week" | "month" | "year" | null {
  const normalized = value?.toLowerCase();
  return normalized === "day" ||
    normalized === "week" ||
    normalized === "month" ||
    normalized === "year"
    ? normalized
    : null;
}

export interface ClassifiedSubscriptionChange {
  classification: PlanChangeClassification;
  targetInterval: "day" | "week" | "month" | "year";
  shorterInterval: boolean;
  policy?: SubscriptionChangePolicy;
}

/** Classify a subscription transition from explicit rank and cadence. */
export function classifySubscriptionChange(
  config: ParsedBursarConfig,
  currentPlan: string,
  currentRank: number,
  currentIntervalValue: string | null | undefined,
  targetOffer: SubscriptionOffer,
  currentIntervalCount: number | null | undefined = 1,
  sameOffer = true,
): ClassifiedSubscriptionChange {
  const targetDefinition = config.plans[targetOffer.plan];
  if (!targetDefinition) {
    throw new CommerceResourceNotFoundError("Subscription plan is absent from the catalog");
  }
  const currentInterval = normalizeInterval(currentIntervalValue);
  const targetInterval = normalizeInterval(targetOffer.billingInterval.unit);
  if (!currentInterval || !targetInterval) {
    throw new CommerceResourceNotFoundError("Subscription cadence is unknown");
  }

  let classification: PlanChangeClassification;
  if (
    targetOffer.plan === currentPlan &&
    targetInterval === currentInterval &&
    targetOffer.billingInterval.count === (currentIntervalCount ?? 1)
  ) {
    classification = sameOffer ? "unchanged" : "lateral";
  } else if (targetDefinition.rank > currentRank) {
    classification = "upgrade";
  } else if (targetDefinition.rank < currentRank) {
    classification = "downgrade";
  } else if (targetOffer.plan !== currentPlan) {
    classification = "lateral";
  } else {
    classification = "cadence_change";
  }
  const policy =
    classification === "unchanged"
      ? undefined
      : config.commerce.subscriptionChanges?.[classification];
  if (classification !== "unchanged" && !policy) {
    throw new MissingPlanChangePolicyError(classification);
  }
  const days = { day: 1, week: 7, month: 30.4375, year: 365.25 };
  const shorterInterval =
    days[targetInterval] * targetOffer.billingInterval.count <
    days[currentInterval] * (currentIntervalCount ?? 1);
  return { classification, targetInterval, policy, shorterInterval };
}
