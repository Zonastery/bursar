import Ajv2020, { type ErrorObject } from "ajv/dist/2020.js";
import addFormats from "ajv-formats";
import { Decimal } from "decimal.js";
import { z } from "zod";

import schema from "./generated/canonical-config.schema.json" with { type: "json" };
import authoringSchema from "./generated/pricing-config.schema.json" with { type: "json" };
import { discoverEntitlements } from "./config/exposures.js";
import { ConfigError } from "./errors.js";
import { normalizeValidatedConfig } from "./config/normalize.js";
import type { ProviderEnvironment } from "./providers/environment.js";
import { parseEntitlements } from "./config/parse-access.js";
import { parseCommerce } from "./config/parse-commerce.js";
import { parseCredits } from "./config/parse-credits.js";
import { parsePlans } from "./config/parse-plans.js";
import { parsePricing } from "./config/parse-pricing.js";
import { asObject, parseDuration, semanticError, type JsonObject } from "./config/parse-utils.js";
import { isJsonObject, type JsonValue } from "./shared/json.js";
import type {
  BursarConfigData,
  CanonicalBursarConfigData,
  PlanRolloutStrategy,
  ParsedBursarConfig,
  CommerceConfig,
} from "./config/types.js";

export type * from "./config/types.js";

const ajv = new Ajv2020({
  allErrors: true,
  strict: false,
  // Configs loaded from files cannot contain these values, so reject them at
  // the programmatic dictionary boundary as well. Decimal accepts Infinity
  // and NaN, which would otherwise leak invalid monetary values downstream.
  strictNumbers: true,
});
addFormats(ajv, { mode: "full" });
// Compile the same standard JSON Schema that is published to consumers.
const validateStructure = ajv.compile(authoringSchema);
const validateCanonical = ajv.compile({ ...schema, $id: "urn:bursar:canonical-config" });
const jsonConfigSchema = z.record(z.string(), z.json());
const primitiveSchema = z.union([z.string(), z.number(), z.boolean(), z.null()]);

function formatAjvErrors(errors: ErrorObject[] | null | undefined): string {
  if (!errors?.length) return "configuration does not match the Bursar schema";
  // Charge schemas use disjunctions, so AJV reports errors from every other
  // charge shape as well. Prefer the concrete decimal field failures; retain
  // the complete AJV errors on ConfigError for callers needing all details.
  const chargeDecimalErrors = errors.flatMap((error) => {
    const match = error.schemaPath.match(
      /^#\/\$defs\/(?:FlatCharge|PerUnitCharge|PackageCharge|GraduatedTier)\/properties\/(amount|rate|unit_size|units|up_to)(?:\/anyOf\/0)?\/(pattern|not)$/,
    );
    if (!match) return [];
    const path = error.instancePath.replace(/^\//, "").replaceAll("/", ".");
    const positive = ["unit_size", "units", "up_to"].includes(match[1]!);
    return [`${path} must be ${positive ? "greater than zero" : "a non-negative decimal"}`];
  });
  if (chargeDecimalErrors.length) return [...new Set(chargeDecimalErrors)].join("; ");
  const useful = errors.filter((error) => !["oneOf", "anyOf"].includes(error.keyword));
  const candidates = useful.length ? useful : errors;
  return [
    ...new Set(
      candidates.map((error) => {
        const path = error.instancePath || "$";
        if (error.keyword === "additionalProperties")
          return `${path} contains unknown field '${String(error.params.additionalProperty)}'`;
        if (error.keyword === "required")
          return `${path}.${String(error.params.missingProperty)} is required`;
        if (error.keyword === "enum")
          return `${path} must be one of ${JSON.stringify(error.params.allowedValues)}`;
        if (error.keyword === "const")
          return `${path} must equal ${JSON.stringify(error.params.allowedValue)}`;
        return `${path} ${error.message ?? error.keyword}`;
      }),
    ),
  ].join("; ");
}

// Ajv and object-copying libraries can silently ignore an own __proto__ key.
// Reject it before either validation or normalization so input is never dropped.
// The check runs before the schema can establish the domain type.
// oxlint-disable-next-line anti-slop/no-object-parameters
function rejectPrototypeKeys(data: object): void {
  const pending: object[] = [data];
  const seen = new WeakSet<object>();
  while (pending.length > 0) {
    const value = pending.pop()!;
    if (seen.has(value)) continue;
    seen.add(value);
    for (const key of Object.keys(value)) {
      if (key === "__proto__")
        throw new ConfigError("configuration contains invalid field '__proto__'");
      // SAFETY: Object.keys returns own string keys of this object. Values remain untrusted.
      // oxlint-disable-next-line anti-slop/no-unsafe-dictionary-type
      const child: unknown = (value as Record<string, unknown>)[key];
      // Untrusted input must be traversed before it can be parsed.
      // oxlint-disable-next-line anti-slop/no-runtime-typeof
      if (child !== null && typeof child === "object") pending.push(child);
    }
  }
}

function subscriptionPlanKeys(commerce: CommerceConfig): Set<string> {
  const plans = new Set<string>();
  for (const offer of Object.values(commerce.offers)) {
    if (offer.type === "subscription") plans.add(offer.plan);
  }
  return plans;
}

export function loadConfigFromDict<T extends object>(
  data: T,
  environment?: ProviderEnvironment,
): ParsedBursarConfig {
  rejectPrototypeKeys(data);
  const json = jsonConfigSchema.safeParse(data);
  if (!json.success) throw new ConfigError("configuration must contain only JSON values");
  const pricingInput = isJsonObject(json.data.pricing) ? json.data.pricing : {};
  const operationsInput = isJsonObject(pricingInput.operations) ? pricingInput.operations : {};
  const cardsInput = isJsonObject(pricingInput.rate_cards) ? pricingInput.rate_cards : {};
  const standardInput = isJsonObject(cardsInput.standard) ? cardsInput.standard : {};
  const explicit = isJsonObject(standardInput.operations) ? standardInput.operations : {};
  const inlinePrices = new Set(
    Object.entries(operationsInput)
      .filter(
        ([key, operation]) =>
          isJsonObject(operation) &&
          (Object.hasOwn(operation, "charge") || Object.hasOwn(operation, "rules")) &&
          !Object.hasOwn(explicit, key),
      )
      .map(([key]) => key),
  );
  const raw = normalizeValidatedConfig(json.data, environment);
  if (!validateStructure(raw)) {
    let message = formatAjvErrors(validateStructure.errors);
    for (const key of inlinePrices) {
      message = message
        .replaceAll(`pricing.rate_cards.standard.operations.${key}`, `pricing.operations.${key}`)
        .replaceAll(`/pricing/rate_cards/standard/operations/${key}`, `/pricing/operations/${key}`);
    }
    throw new ConfigError(message, validateStructure.errors ?? []);
  }
  // Zod checks JSON-only values and returns an owned deep copy. Normalization
  // can modify that copy without mutating the caller or cloning it again.
  const pricing = raw.pricing == null ? undefined : parsePricing(raw.pricing, inlinePrices);
  const credits = parseCredits(asObject(raw.credits, "credits"));
  const entitlements = parseEntitlements(raw.entitlements);
  const commerce = parseCommerce(raw.commerce, credits);
  const subscriptionPlans = subscriptionPlanKeys(commerce);
  const parsedPlans = parsePlans(raw.plans, pricing, credits, entitlements, subscriptionPlans);

  for (const [offerKey, offer] of Object.entries(commerce.offers)) {
    if (offer.type === "subscription" && !Object.hasOwn(parsedPlans, offer.plan)) {
      semanticError(`commerce.offers.${offerKey}.plan references unknown plan '${offer.plan}'`);
    }
  }
  for (const [programKey, program] of Object.entries(credits.grantPrograms)) {
    const unknown = program.eligibility.plans.filter((plan) => !Object.hasOwn(parsedPlans, plan));
    if (unknown.length) {
      semanticError(`grant program '${programKey}' references unknown plans ${unknown.join(", ")}`);
    }
  }

  const catalogRaw = asObject(raw.catalog ?? {});
  const defaultPlan = catalogRaw.default_plan == null ? undefined : String(catalogRaw.default_plan);
  if (defaultPlan != null && !Object.hasOwn(parsedPlans, defaultPlan)) {
    semanticError(`catalog.default_plan references unknown plan '${defaultPlan}'`);
  }
  if (Object.keys(parsedPlans).length > 0 && defaultPlan == null) {
    semanticError("catalog.default_plan is required when plans are configured");
  }
  const subscriptionEndPlan =
    catalogRaw.subscription_end_plan == null ? undefined : String(catalogRaw.subscription_end_plan);
  if (subscriptionEndPlan != null && !Object.hasOwn(parsedPlans, subscriptionEndPlan)) {
    semanticError(`catalog.subscription_end_plan references unknown plan '${subscriptionEndPlan}'`);
  }
  const result: ParsedBursarConfig = {
    version: 1,
    catalog: { pastDueGrace: { unit: "day", count: 7 } },
    credits,
    entitlements,
    plans: parsedPlans,
    commerce,
  };
  if (defaultPlan != null) result.catalog.defaultPlan = defaultPlan;
  if (subscriptionEndPlan != null) result.catalog.subscriptionEndPlan = subscriptionEndPlan;
  if (catalogRaw.past_due_grace != null)
    result.catalog.pastDueGrace = parseDuration(catalogRaw.past_due_grace);
  if (pricing != null) result.pricing = pricing;
  discoverEntitlements(result);
  canonicalConfig(result);
  return result;
}

type SnakeCaseObject = JsonObject | BursarConfigData | ParsedBursarConfig;
type SnakeCaseValue = JsonValue | Decimal | SnakeCaseObject;

function isSnakeCaseObject(value: SnakeCaseValue): value is SnakeCaseObject {
  return Object.prototype.toString.call(value) === "[object Object]";
}

function toSnakeCase(value: SnakeCaseValue): JsonValue {
  if (value instanceof Decimal) return value.toFixed();
  const primitive = primitiveSchema.safeParse(value);
  if (primitive.success) return primitive.data;
  if (Array.isArray(value)) return value.map((child) => toSnakeCase(child));
  if (!isSnakeCaseObject(value))
    throw new ConfigError("configuration contains an unsupported value");
  const result: JsonObject = {};
  for (const [key, child] of Object.entries(value)) {
    if (child === undefined) continue;
    result[key.replace(/[A-Z]/g, (letter) => `_${letter.toLowerCase()}`)] = toSnakeCase(child);
  }
  return result;
}

function canonicalConfig(data: ParsedBursarConfig): CanonicalBursarConfigData & JsonObject {
  const canonical = asObject(toSnakeCase(data), "canonical config");
  if (!validateCanonical(canonical)) {
    throw new ConfigError(
      `canonical configuration is invalid: ${formatAjvErrors(validateCanonical.errors)}`,
      validateCanonical.errors ?? [],
    );
  }
  // SAFETY: The canonical schema validator checked the entire serialized document.
  return canonical as CanonicalBursarConfigData & JsonObject;
}

export function canonicalBursarConfigDict<T extends object>(
  data: T,
  environment?: ProviderEnvironment,
): CanonicalBursarConfigData {
  return canonicalConfig(loadConfigFromDict(data, environment));
}

/** Serialize an already parsed configuration without re-validating camelCase fields as raw input. */
export function canonicalParsedBursarConfigDict(
  data: ParsedBursarConfig,
): CanonicalBursarConfigData & JsonObject {
  return canonicalConfig(data);
}

/** Validate rollout references and strategies against its target catalog. */
export function validateCatalogRollout(
  config: ParsedBursarConfig,
  rollout: Record<string, PlanRolloutStrategy>,
): Record<string, PlanRolloutStrategy> {
  const parsed = z
    .record(z.string(), z.enum(["immediate", "next_renewal", "new_assignments_only"]))
    .safeParse(rollout);
  if (!parsed.success) throw new ConfigError("Invalid catalog rollout");
  for (const planKey of Object.keys(parsed.data)) {
    if (!Object.hasOwn(config.plans, planKey)) {
      throw new ConfigError(`rollout references unknown plan '${planKey}'`);
    }
  }
  return parsed.data;
}
