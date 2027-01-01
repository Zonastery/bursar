import { resolveOperationPricing } from "./parse-pricing.js";
import {
  asArray,
  asInteger,
  asObject,
  storedCredit,
  asString,
  asStringArray,
  identifier,
  parseWindow,
  semanticError,
  validateIdentifiers,
} from "./parse-utils.js";
import type { JsonValue } from "../shared/json.js";
import type {
  CreditsConfig,
  EntitlementsConfig,
  FeatureValue,
  PlanDefinition,
  PlanRolloutStrategy,
  PricingConfig,
  QuotaDefinition,
} from "./types.js";
import { z } from "zod";

const rolloutSchema = z.enum(["immediate", "next_renewal", "new_assignments_only"]);
const enforcementSchema = z.enum(["block", "allow"]);
interface PlanCatalog {
  [planKey: string]: PlanDefinition;
}

const booleanFeature = z.boolean();
const integerFeature = z.int();
const stringFeature = z.string();

function parseFeatureValue(
  planKey: string,
  featureKey: string,
  value: JsonValue,
  entitlements: EntitlementsConfig,
): FeatureValue {
  const definition = Object.hasOwn(entitlements.features, featureKey)
    ? entitlements.features[featureKey]
    : undefined;
  if (!definition) semanticError(`plans.${planKey} references unknown feature '${featureKey}'`);
  const path = `plans.${planKey}.features.${featureKey}`;
  switch (definition.type) {
    case "boolean": {
      const parsed = booleanFeature.safeParse(value);
      if (!parsed.success) semanticError(`${path} must be boolean`);
      return parsed.data;
    }
    case "integer": {
      const parsed = integerFeature.safeParse(value);
      if (!parsed.success) semanticError(`${path} must be integer`);
      if (definition.expose && parsed.data < 0)
        semanticError(`${path} capacity must be nonnegative`);
      if (definition.minimum != null && parsed.data < definition.minimum)
        semanticError(`${path} is below the feature minimum`);
      if (definition.maximum != null && parsed.data > definition.maximum)
        semanticError(`${path} exceeds the feature maximum`);
      return parsed.data;
    }
    case "enum": {
      const parsed = stringFeature.safeParse(value);
      if (!parsed.success || !definition.values.includes(parsed.data))
        semanticError(`${path} has an invalid enum value`);
      return parsed.data;
    }
    case "string": {
      const parsed = stringFeature.safeParse(value);
      if (!parsed.success) semanticError(`${path} must be string`);
      if (definition.pattern != null && !new RegExp(definition.pattern).test(parsed.data))
        semanticError(`${path} does not match the feature pattern`);
      return parsed.data;
    }
  }
}

export function parsePlans(
  value: JsonValue | undefined,
  pricing: PricingConfig | undefined,
  credits: CreditsConfig,
  entitlements: EntitlementsConfig,
  subscriptionPlans: Set<string>,
): PlanCatalog {
  const raw = asObject(value ?? {});
  validateIdentifiers(raw, "plans");
  const plans: PlanCatalog = {};

  for (const [planKey, input] of Object.entries(raw)) {
    const plan = asObject(input);
    const evolution = plan.evolution == null ? undefined : asObject(plan.evolution);
    const parsedRollout = rolloutSchema.safeParse(
      evolution?.default_rollout ?? (subscriptionPlans.has(planKey) ? "next_renewal" : "immediate"),
    );
    if (!parsedRollout.success) {
      semanticError(`plans.${planKey}.evolution.default_rollout is invalid`);
    }
    const defaultRollout: PlanRolloutStrategy = parsedRollout.data;
    const rateCard = plan.rate_card == null ? undefined : asString(plan.rate_card);
    const access = plan.allowed_operations ?? "none";
    const allowedOperations =
      access === "all" || access === "none"
        ? access
        : asStringArray(access, `plans.${planKey}.allowed_operations`);
    if (allowedOperations === "all" && !pricing)
      semanticError(`plans.${planKey}.allowed_operations all requires pricing`);
    if (Array.isArray(allowedOperations)) {
      if (!allowedOperations.length)
        semanticError(`plans.${planKey}.allowed_operations must not be empty`);
      if (new Set(allowedOperations).size !== allowedOperations.length)
        semanticError(`plans.${planKey}.allowed_operations must not contain duplicates`);
    }
    if (rateCard != null && !Object.hasOwn(pricing?.rateCards ?? {}, rateCard)) {
      semanticError(`plans.${planKey}.rate_card references unknown rate card '${rateCard}'`);
    }
    const operationsToValidate =
      allowedOperations === "all"
        ? Object.keys(pricing?.operations ?? {})
        : allowedOperations === "none"
          ? []
          : allowedOperations;
    for (const operation of operationsToValidate) {
      identifier(operation, `plans.${planKey}.allowed_operations`);
      if (!pricing || !Object.hasOwn(pricing.operations, operation)) {
        semanticError(`plans.${planKey} references unknown operation '${operation}'`);
      }
      if (rateCard == null || !resolveOperationPricing(pricing, rateCard, operation)) {
        semanticError(`plans.${planKey} enables '${operation}' without pricing`);
      }
    }

    const featuresRaw = asObject(plan.features ?? {});
    validateIdentifiers(featuresRaw, `plans.${planKey}.features`);
    const features: PlanDefinition["features"] = Object.fromEntries(
      Object.entries(featuresRaw).map(([key, value]) => [
        key,
        parseFeatureValue(planKey, key, value, entitlements),
      ]),
    );

    const quotasRaw = asObject(plan.quotas ?? {});
    validateIdentifiers(quotasRaw, `plans.${planKey}.quotas`);
    const quotas: Record<string, QuotaDefinition> = {};
    for (const [quotaKey, quotaInput] of Object.entries(quotasRaw)) {
      const quota = asObject(quotaInput);
      const path = `plans.${planKey}.quotas.${quotaKey}`;
      const operation = asString(quota.operation);
      const measure = asString(quota.measure);
      const emitAtPercent = asArray(quota.emit_at_percent ?? [100], `${path}.emit_at_percent`).map(
        (threshold, index) => asInteger(threshold, `${path}.emit_at_percent[${index}]`),
      );
      if (
        emitAtPercent.some(
          (threshold, index) => threshold > 100 || threshold <= (emitAtPercent[index - 1] ?? 0),
        )
      ) {
        semanticError(`${path}.emit_at_percent must be unique, increasing, and between 1 and 100`);
      }
      if (
        !pricing ||
        !Object.hasOwn(pricing.operations, operation) ||
        !Object.hasOwn(pricing.operations[operation]?.measures ?? {}, measure)
      ) {
        semanticError(`${path} references an unknown operation measure`);
      }
      quotas[quotaKey] = {
        operation,
        measure,
        limit: storedCredit(quota.limit, `${path}.limit`),
        window: parseWindow(quota.window, `${path}.window`),
        enforcement: enforcementSchema.parse(quota.enforcement),
        emitAtPercent,
      };
    }

    const creditLine =
      plan.credit_line == null
        ? undefined
        : storedCredit(plan.credit_line, `plans.${planKey}.credit_line`, true);
    const concurrencyRaw = plan.concurrency == null ? undefined : asObject(plan.concurrency);
    const operationsRaw = asObject(concurrencyRaw?.operations ?? {});
    validateIdentifiers(operationsRaw, `plans.${planKey}.concurrency.operations`);
    for (const operation of Object.keys(operationsRaw)) {
      if (!Object.hasOwn(pricing?.operations ?? {}, operation))
        semanticError(
          `plans.${planKey}.concurrency.operations references unknown operation '${operation}'`,
        );
    }
    let creditAllowance: PlanDefinition["creditAllowance"];
    if (plan.credit_allowance != null) {
      const allowance = asObject(plan.credit_allowance);
      const path = `plans.${planKey}.credit_allowance`;
      creditAllowance = {
        amount: storedCredit(allowance.amount, `${path}.amount`),
        priority: asInteger(allowance.priority ?? 0),
        window: parseWindow(allowance.window, `${path}.window`),
      };
      if (creditAllowance.priority < 0) semanticError(`${path}.priority must be non-negative`);
      if (credits.defaultBucket == null) semanticError(`${path} requires credits.default_bucket`);
    }

    const parsedPlan: PlanDefinition = {
      displayName: asString(plan.display_name),
      rank: asInteger(plan.rank ?? 0),
      allowedOperations,
      features,
      quotas,
      evolution: { defaultRollout },
    };
    if (plan.description != null) parsedPlan.description = asString(plan.description);
    if (rateCard != null) parsedPlan.rateCard = rateCard;
    if (creditAllowance != null) parsedPlan.creditAllowance = creditAllowance;
    if (creditLine != null) parsedPlan.creditLine = creditLine;
    if (concurrencyRaw != null) {
      parsedPlan.concurrency = {
        operations: Object.fromEntries(
          Object.entries(operationsRaw).map(([key, value]) => [key, asInteger(value)]),
        ),
      };
      if (concurrencyRaw.max_in_flight != null)
        parsedPlan.concurrency.maxInFlight = asInteger(concurrencyRaw.max_in_flight);
    }
    plans[planKey] = parsedPlan;
  }
  return plans;
}
