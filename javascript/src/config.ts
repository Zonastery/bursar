import Ajv2020, { type ErrorObject } from "ajv/dist/2020.js";
import addFormats from "ajv-formats";
import { Decimal } from "decimal.js";
import { z } from "zod";

import schema from "./generated/pricing-config.schema.json" with { type: "json" };
import { ConfigError } from "./errors.js";
import { normalizeValidatedConfig } from "./config/normalize.js";
import type { ProviderEnvironment } from "./providers/environment.js";
import { parseAdmission, parseEntitlements } from "./config/parse-access.js";
import { parseCommerce } from "./config/parse-commerce.js";
import { parseCredits } from "./config/parse-credits.js";
import { parsePlans } from "./config/parse-plans.js";
import { parsePricing } from "./config/parse-pricing.js";
import { asObject, semanticError, type JsonObject } from "./config/parse-utils.js";
import type { JsonValue } from "./shared/json.js";
import type {
  BursarConfigData,
  CatalogRollout,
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
const validateStructure = ajv.compile<BursarConfigData>(schema);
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
  if (!validateStructure(data)) {
    throw new ConfigError(
      formatAjvErrors(validateStructure.errors),
      validateStructure.errors ?? [],
    );
  }
  // Zod checks JSON-only values and returns an owned deep copy. Normalization
  // can modify that copy without mutating the caller or cloning it again.
  const json = jsonConfigSchema.safeParse(data);
  if (!json.success) throw new ConfigError("configuration must contain only JSON values");
  const raw = normalizeValidatedConfig(json.data, environment);
  const pricing = raw.pricing == null ? undefined : parsePricing(raw.pricing);
  const credits = parseCredits(asObject(raw.credits, "credits"));
  const entitlements = parseEntitlements(raw.entitlements);
  const admission = parseAdmission(raw.admission);

  for (const [policyKey, policy] of Object.entries(admission.policies)) {
    const unknown = [
      ...Object.keys(policy.operations),
      ...Object.keys(policy.deferredSettlement ?? {}),
    ].filter((operation) => !Object.hasOwn(pricing?.operations ?? {}, operation));
    for (const feature of Object.values(policy.deferredSettlement ?? {})) {
      if (entitlements.features[feature]?.type !== "boolean") {
        semanticError(
          `admission policy '${policyKey}' references unknown or non-boolean feature '${feature}'`,
        );
      }
    }
    if (unknown.length) {
      semanticError(
        `admission policy '${policyKey}' references unknown operations ${unknown.join(", ")}`,
      );
    }
  }

  const commerce = parseCommerce(raw.commerce, credits);
  const subscriptionPlans = subscriptionPlanKeys(commerce);
  const plans = parsePlans(raw.plans, pricing, credits, entitlements, admission, subscriptionPlans);

  for (const [offerKey, offer] of Object.entries(commerce.offers)) {
    if (offer.type === "subscription" && !Object.hasOwn(plans, offer.plan)) {
      semanticError(`commerce.offers.${offerKey}.plan references unknown plan '${offer.plan}'`);
    }
  }
  for (const [programKey, program] of Object.entries(credits.grantPrograms)) {
    const unknown = program.eligibility.plans.filter((plan) => !Object.hasOwn(plans, plan));
    if (unknown.length) {
      semanticError(`grant program '${programKey}' references unknown plans ${unknown.join(", ")}`);
    }
  }

  const catalogRaw = asObject(raw.catalog ?? {});
  const defaultPlan = catalogRaw.default_plan == null ? undefined : String(catalogRaw.default_plan);
  if (defaultPlan != null && !Object.hasOwn(plans, defaultPlan)) {
    semanticError(`catalog.default_plan references unknown plan '${defaultPlan}'`);
  }
  if (Object.keys(plans).length > 0 && defaultPlan == null) {
    semanticError("catalog.default_plan is required when plans are configured");
  }
  const subscriptionEndPlan =
    catalogRaw.subscription_end_plan == null ? undefined : String(catalogRaw.subscription_end_plan);
  if (subscriptionEndPlan != null && !Object.hasOwn(plans, subscriptionEndPlan)) {
    semanticError(`catalog.subscription_end_plan references unknown plan '${subscriptionEndPlan}'`);
  }
  const result: ParsedBursarConfig = {
    version: 1,
    catalog: {},
    credits,
    entitlements,
    admission,
    plans,
    commerce,
  };
  if (defaultPlan != null) result.catalog.defaultPlan = defaultPlan;
  if (subscriptionEndPlan != null) result.catalog.subscriptionEndPlan = subscriptionEndPlan;
  if (pricing != null) result.pricing = pricing;
  return result;
}

type SnakeCaseObject = JsonObject | BursarConfigData | ParsedBursarConfig | CatalogRollout;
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

function canonicalConfig(data: ParsedBursarConfig): BursarConfigData & JsonObject {
  const canonical = asObject(toSnakeCase(data), "canonical config");
  if (!validateStructure(canonical)) {
    throw new ConfigError(
      `canonical configuration is invalid: ${formatAjvErrors(validateStructure.errors)}`,
      validateStructure.errors ?? [],
    );
  }
  return canonical;
}

export function canonicalBursarConfigDict<T extends object>(
  data: T,
  environment?: ProviderEnvironment,
): BursarConfigData {
  return canonicalConfig(loadConfigFromDict(data, environment));
}

/** Serialize an already parsed configuration without re-validating camelCase fields as raw input. */
export function canonicalParsedBursarConfigDict(
  data: ParsedBursarConfig,
): BursarConfigData & JsonObject {
  return canonicalConfig(data);
}

const rolloutPlanSchema = z
  .strictObject({
    effective: z.enum(["immediate", "next_renewal", "new_assignments_only"]),
    include_pinned: z.boolean().nullable().optional(),
    includePinned: z.boolean().nullable().optional(),
  })
  .superRefine((plan, context) => {
    if (plan.include_pinned !== undefined && plan.includePinned !== undefined) {
      context.addIssue({
        code: "custom",
        message: "must not set both include_pinned and includePinned",
      });
    }
  })
  .transform((plan) => ({
    effective: plan.effective,
    includePinned: plan.include_pinned ?? plan.includePinned ?? false,
  }));

const catalogRolloutSchema = z
  .strictObject({
    plans: z
      .record(
        z.string().regex(/^[a-z][a-z0-9_]*$/, "must be a snake_case identifier"),
        rolloutPlanSchema,
      )
      .nullable()
      .optional(),
  })
  .transform((rollout) => ({ plans: rollout.plans ?? {} }));

/** Parse one strict rollout manifest, accepting wire and JavaScript field names. */
export function loadCatalogRollout<T>(data?: T): CatalogRollout {
  const parsed = catalogRolloutSchema.safeParse(data === undefined ? {} : data);
  if (!parsed.success) {
    const issues = parsed.error.issues.map((issue) => {
      const path = ["rollout", ...issue.path].join(".");
      if (issue.code === "unrecognized_keys")
        return `${path} contains unknown field '${issue.keys[0]}'`;
      return `${path} ${issue.message}`;
    });
    throw new ConfigError(issues.join("; "));
  }
  return parsed.data;
}

/** Serialize a rollout manifest for the catalog activation RPC. */
export function canonicalCatalogRolloutDict<T>(data?: T): JsonObject {
  return asObject(toSnakeCase(loadCatalogRollout(data)), "canonical rollout");
}

/** Validate rollout references and renewal timing against its target catalog. */
export function validateCatalogRollout(
  config: ParsedBursarConfig,
  rollout: CatalogRollout,
): CatalogRollout {
  const subscriptionPlans = subscriptionPlanKeys(config.commerce);
  for (const [planKey, policy] of Object.entries(rollout.plans)) {
    if (!Object.hasOwn(config.plans, planKey)) {
      throw new ConfigError(`rollout.plans references unknown plan '${planKey}'`);
    }
    if (policy.effective === "next_renewal" && !subscriptionPlans.has(planKey)) {
      throw new ConfigError(
        `rollout.plans.${planKey}.effective=next_renewal requires a subscription offer`,
      );
    }
  }
  return rollout;
}
