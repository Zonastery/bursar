import { ConfigError } from "../errors.js";
import type { JsonObject, JsonValue } from "../shared/json.js";

import { PROVIDER_ENVIRONMENTS, type ProviderEnvironment } from "../providers/environment.js";
function object(value: JsonValue | undefined): value is JsonObject {
  // Input was validated as JSON before this shape check.
  // oxlint-disable-next-line anti-slop/no-runtime-typeof
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

type Form = (value: JsonValue, path: string) => JsonValue;

const decimal: Form = (value, path) => {
  if (typeof value !== "number") return value;
  if (!Number.isInteger(value))
    throw new ConfigError(`${path}: write decimals as strings, for example "0.5"`);
  return Number.isSafeInteger(value) ? String(value) : value;
};
const interval: Form = (value) => {
  if (typeof value !== "string") return value;
  const match = /^(?:(\d+) )?(second|minute|hour|day|week|month|year)s?$/.exec(value);
  return match ? { unit: match[2]!, count: Number(match[1] ?? 1) } : value;
};
const windowForm =
  (calendar = false): Form =>
  (value, path) => {
    if (typeof value === "string") {
      const expanded = interval(value, path);
      if (object(expanded))
        return calendar
          ? { type: "calendar", ...expanded, timezone: "UTC" }
          : { type: "plan_assignment", interval: expanded, timezone: "UTC" };
    }
    if (object(value))
      for (const key of ["interval", "duration"])
        if (value[key] !== undefined) value[key] = interval(value[key]!, `${path}.${key}`);
    return value;
  };
const expiry: Form = (value, path) => {
  if (typeof value === "string") {
    if (value === "never" || value === "subscription_end") return { type: value };
    const expanded = interval(value, path);
    if (object(expanded)) return { type: "after_grant", interval: expanded, timezone: "UTC" };
  }
  if (object(value)) {
    if (value.interval !== undefined) value.interval = interval(value.interval, `${path}.interval`);
    if (value.window !== undefined) value.window = windowForm()(value.window, `${path}.window`);
  }
  return value;
};
const charge: Form = (value, path) => {
  if (typeof value === "string" || typeof value === "number") {
    if (typeof value === "string" && !/^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(value))
      return { type: "expression", formula: value };
    return { type: "flat", amount: decimal(value, path) };
  }
  if (object(value)) {
    for (const key of ["amount", "rate", "units", "unit_size"])
      if (value[key] !== undefined) value[key] = decimal(value[key]!, `${path}.${key}`);
    if (Array.isArray(value.tiers))
      value.tiers.forEach((tier, index) => {
        if (object(tier))
          for (const key of ["up_to", "rate"])
            if (tier[key] !== undefined)
              tier[key] = decimal(tier[key]!, `${path}.tiers[${index}].${key}`);
      });
    if (Array.isArray(value.components))
      value.components = value.components.map((item, index) =>
        charge(item, `${path}.components[${index}]`),
      );
  }
  return value;
};
const matcher: Form = (value, path) => {
  if (Array.isArray(value))
    return { op: "in", values: value.map((v, i) => decimal(v, `${path}[${i}]`)) };
  if (!object(value)) return { op: "eq", value: decimal(value, path) };
  if ((value.op === "eq" || value.op === "prefix") && value.value !== undefined)
    value.value = decimal(value.value, `${path}.value`);
  if ((value.op === "in" || value.op === "not_in") && Array.isArray(value.values))
    value.values = value.values.map((v, i) => decimal(v, `${path}.values[${i}]`));
  for (const key of ["gt", "gte", "lt", "lte"])
    if (value[key] !== undefined) value[key] = decimal(value[key]!, `${path}.${key}`);
  return value;
};
const measure: Form = (value, path) => {
  if (typeof value === "string") return { unit: value };
  if (object(value) && value.default !== undefined)
    value.default = decimal(value.default, `${path}.default`);
  return value;
};
const feature: Form = (value) =>
  typeof value === "boolean" ||
  typeof value === "string" ||
  (typeof value === "number" && Number.isInteger(value))
    ? { type: typeof value === "number" ? "integer" : typeof value, default: value }
    : value;
const range =
  (isDecimal = false): Form =>
  (value, path) => {
    if (typeof value === "string" || typeof value === "number") {
      const scalar = isDecimal ? decimal(value, path) : value;
      return { minimum: scalar, maximum: scalar, default: scalar };
    }
    if (isDecimal && object(value))
      for (const key of ["minimum", "maximum", "default"])
        if (value[key] !== undefined) value[key] = decimal(value[key]!, `${path}.${key}`);
    return value;
  };
const dimension: Form = (value) =>
  typeof value === "string" ? { type: value, required: true } : value;

const SHORT_FORMS: Array<[string, Form]> = [
  ["catalog.past_due_grace", interval],
  ["credits.on_signup", decimal],
  ["credits.display.units_per_major", decimal],
  ["credits.buckets.*.expiry", expiry],
  ["credits.grant_programs.*.awards.*.amount", decimal],
  ["credits.grant_programs.*.awards.*.expiry", expiry],
  ["pricing.operations.*.measures.*", measure],
  ["pricing.operations.*.dimensions.*", dimension],
  ["pricing.operations.*.charge", charge],
  ["pricing.operations.*.rules.*.charge", charge],
  ["pricing.operations.*.rules.*.when.*", matcher],
  ["pricing.rate_cards.*.operations.*.charge", charge],
  ["pricing.rate_cards.*.operations.*.rules.*.charge", charge],
  ["pricing.rate_cards.*.operations.*.rules.*.when.*", matcher],
  ["entitlements.features.*", feature],
  ["plans.*.credit_line", decimal],
  ["plans.*.credit_allowance.amount", decimal],
  ["plans.*.credit_allowance.window", windowForm()],
  ["plans.*.quotas.*.limit", decimal],
  ["plans.*.quotas.*.window", windowForm()],
  ["commerce.offers.*.billing_interval", interval],
  ["commerce.offers.*.trial", interval],
  ["commerce.offers.*.credits_per_unit", decimal],
  ["commerce.offers.*.quantity", range()],
  ["commerce.offers.*.expiry", expiry],
  ["commerce.offers.*.cycle_grant.amount", decimal],
  ["commerce.offers.*.cycle_grant.expiry", expiry],
  ["commerce.auto_recharge.balance_below", range(true)],
  ["commerce.auto_recharge.quantity", range()],
  ["commerce.auto_recharge.limits.window", windowForm(true)],
  ["commerce.auto_recharge.limits.cooldown", interval],
];

function expand(node: JsonValue, parts: string[], form: Form, path = ""): void {
  const [key, ...rest] = parts;
  if (!key || (!object(node) && !Array.isArray(node))) return;
  if (Array.isArray(node)) {
    if (key !== "*") return;
    node.forEach((value, index) => {
      const here = `${path}[${index}]`;
      if (rest.length) expand(value, rest, form, here);
      else node[index] = form(value, here);
    });
  } else {
    for (const name of key === "*" ? Object.keys(node) : Object.hasOwn(node, key) ? [key] : []) {
      const value = node[name]!;
      const here = path ? `${path}.${name}` : name;
      if (rest.length) expand(value, rest, form, here);
      else node[name] = form(value, here);
    }
  }
}

/** Expand the plan-level integer concurrency shorthand before schema validation. */
export function normalizePlanConcurrency(result: JsonObject): void {
  if (!object(result.plans)) return;
  for (const plan of Object.values(result.plans)) {
    if (object(plan) && typeof plan.concurrency === "number") {
      plan.concurrency = { max_in_flight: plan.concurrency };
    }
  }
}

/** Resolve shorthand and provider bindings for the validated wire configuration. */
export function normalizeConfig(data: JsonObject, environment?: ProviderEnvironment): JsonObject {
  return normalizeValidatedConfig(structuredClone(data), environment);
}

/** Normalize a validated JSON value owned by the caller. */
export function normalizeValidatedConfig(
  result: JsonObject,
  environment?: ProviderEnvironment,
): JsonObject {
  normalizePlanConcurrency(result);
  if (environment != null && !PROVIDER_ENVIRONMENTS.includes(environment))
    throw new ConfigError("invalid provider environment");
  if (
    object(result.catalog) &&
    result.catalog.subscription_end_plan == null &&
    result.catalog.default_plan != null
  )
    result.catalog.subscription_end_plan = result.catalog.default_plan;
  for (const [path, form] of SHORT_FORMS) expand(result, path.split("."), form);
  const credits = (result.credits ??= {});
  if (!object(credits)) throw new ConfigError("credits must be an object");
  const hasSignup = "on_signup" in credits;
  const signup = credits.on_signup;
  delete credits.on_signup;
  if (!("buckets" in credits)) {
    credits.buckets = { default: { priority: 0 } };
    if (!("default_bucket" in credits)) credits.default_bucket = "default";
  }
  if (
    credits.default_bucket == null &&
    object(credits.buckets) &&
    Object.keys(credits.buckets).length === 1
  )
    credits.default_bucket = Object.keys(credits.buckets)[0]!;
  if (hasSignup && signup != null) {
    if (typeof credits.default_bucket !== "string")
      throw new ConfigError("credits.on_signup requires credits.default_bucket");
    const programs = (credits.grant_programs ??= {});
    if (
      !object(programs) ||
      "signup" in programs ||
      Object.values(programs).some(
        (program) => object(program) && program.trigger === "account_created",
      )
    )
      throw new ConfigError("credits.on_signup conflicts with an account_created grant program");
    programs.signup = {
      trigger: "account_created",
      awards: [{ amount: signup, bucket: credits.default_bucket }],
    };
  }
  const pricing = result.pricing;
  if (object(pricing) && object(pricing.operations)) {
    const cards = (pricing.rate_cards ??= {});
    if (!object(cards)) throw new ConfigError("pricing.rate_cards must be an object");
    const shorthand: JsonObject = {};
    for (const [key, operation] of Object.entries(pricing.operations)) {
      if (!object(operation)) continue;
      if (
        !("measures" in operation) ||
        (object(operation.measures) && !Object.keys(operation.measures).length)
      )
        operation.measures = { jobs: { unit: "job", default: "1" } };
      const price: JsonObject = {};
      for (const field of ["rules", "charge"]) {
        if (field in operation) {
          price[field] = operation[field]!;
          delete operation[field];
        }
      }
      if (Object.keys(price).length) shorthand[key] = price;
    }
    if (Object.keys(shorthand).length) {
      cards.standard ??= { operations: {} };
      const standard = cards.standard;
      if (object(standard)) {
        if (standard.extends != null)
          throw new ConfigError(
            "pricing.rate_cards.standard must not extend another card when operations carry prices",
          );
        const operations = (standard.operations ??= {});
        if (object(operations))
          for (const [key, value] of Object.entries(shorthand)) {
            if (!Object.hasOwn(operations, key)) operations[key] = value;
          }
      }
      for (const [cardKey, card] of Object.entries(cards)) {
        if (!object(card)) throw new ConfigError(`pricing.rate_cards.${cardKey} must be an object`);
        if (cardKey !== "standard" && card.extends == null) card.extends = "standard";
      }
    }
  }
  if (object(result.plans))
    for (const [planKey, plan] of Object.entries(result.plans)) {
      if (!object(plan)) continue;
      if (object(pricing) && object(pricing.rate_cards)) {
        const keys = Object.keys(pricing.rate_cards);
        if (plan.rate_card == null) {
          if (Object.hasOwn(pricing.rate_cards, "standard")) plan.rate_card = "standard";
          else if (keys.length === 1 && keys[0] !== undefined) plan.rate_card = keys[0];
        }
        if (object(plan.quotas) && object(pricing.operations))
          for (const [quotaKey, quota] of Object.entries(plan.quotas)) {
            if (!object(quota)) continue;
            if (!("operation" in quota)) {
              if (!Object.hasOwn(pricing.operations, quotaKey))
                throw new ConfigError(
                  `plans.${planKey}.quotas.${quotaKey}.operation is required; possible values: ${Object.keys(pricing.operations).sort().join(", ")}`,
                );
              quota.operation = quotaKey;
            }
            const operation =
              typeof quota.operation === "string" ? pricing.operations[quota.operation] : undefined;
            const measures =
              object(operation) && object(operation.measures) ? operation.measures : {};
            if (!("measure" in quota)) {
              const names = Object.keys(measures);
              if (names.length !== 1)
                throw new ConfigError(
                  `plans.${planKey}.quotas.${quotaKey}.measure is required; possible values: ${names.sort().join(", ")}`,
                );
              quota.measure = names[0]!;
            }
            quota.enforcement ??= "block";
          }
      }
    }
  if (object(result.commerce)) {
    const commerce = result.commerce;
    if (
      commerce.subscription_changes == null &&
      object(commerce.offers) &&
      Object.values(commerce.offers).some((offer) => object(offer) && offer.type === "subscription")
    ) {
      const paddle =
        object(commerce.providers) &&
        Object.values(commerce.providers).some(
          (provider) => object(provider) && provider.type === "paddle",
        );
      commerce.subscription_changes = Object.fromEntries(
        ["upgrade", "downgrade", "lateral", "cadence_change"].map((key) => {
          const renewal = !paddle && (key === "downgrade" || key === "cadence_change");
          return [
            key,
            {
              effective: renewal ? "renewal" : "immediate",
              proration: renewal ? "none" : "prorated",
              payment_failure: "prevent_change",
            },
          ];
        }),
      );
    }
    if (object(commerce.auto_recharge)) {
      const auto = commerce.auto_recharge;
      auto.quantity ??= { minimum: 1, maximum: 1, default: 1 };
      if (object(auto.quantity)) {
        auto.quantity.minimum ??= 1;
        auto.quantity.default ??= 1;
      }
      if (object(auto.limits)) auto.limits.cooldown ??= { unit: "hour", count: 1 };
    }
  }
  if (
    object(result.commerce) &&
    object(result.commerce.providers) &&
    object(result.commerce.offers)
  ) {
    const definitions = result.commerce.providers;
    for (const offer of Object.values(result.commerce.offers)) {
      if (!object(offer) || !object(offer.providers)) continue;
      for (const [key, reference] of Object.entries(offer.providers)) {
        const provider = definitions[key];
        if (!object(reference) || !object(provider) || "type" in reference) continue;
        if (provider.type === "stripe") reference.type = "stripe_price";
        if (provider.type === "paddle") reference.type = "paddle_price";
        if (provider.type === "dodo") reference.type = "dodo_product";
      }
    }
  }

  if (environment != null && object(result.commerce) && object(result.commerce.offers)) {
    for (const offer of Object.values(result.commerce.offers)) {
      if (!object(offer) || !object(offer.providers)) continue;
      for (const reference of Object.values(offer.providers)) {
        if (!object(reference)) continue;
        for (const field of ["price_id", "product_id", "external_id"]) {
          const value = reference[field];
          if (typeof value === "string") reference[field] = { [environment]: value };
        }
      }
    }
  }
  return result;
}
