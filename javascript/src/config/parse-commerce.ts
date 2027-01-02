import {
  storedCredit,
  asInteger,
  asObject,
  asString,
  asStringArray,
  parseAvailability,
  parseBillingInterval,
  parseDuration,
  parseExpiry,
  parseWindow,
  semanticError,
  validateIdentifiers,
} from "./parse-utils.js";
import type { JsonValue } from "../shared/json.js";
import type {
  AutoRechargeGuardrails,
  CommerceConfig,
  CommerceOffer,
  CreditsConfig,
  OfferCommon,
  ProviderDefinition,
  ProviderReference,
  ProviderId,
  SubscriptionChangeClassification,
  SubscriptionChangePolicy,
  TopupOffer,
} from "./types.js";
import { z } from "zod";
import { ConfigError } from "../errors.js";
import type { ProviderEnvironment } from "../providers/environment.js";

/** Whether a provider reference is bound in the selected environment. */
export function hasProviderBinding(
  reference: ProviderReference,
  environment: ProviderEnvironment,
): boolean {
  const id = providerExternalId(reference);
  return typeof id === "string" || id[environment] !== undefined;
}

export function resolveProviderId(value: ProviderId, environment?: ProviderEnvironment): string {
  if (typeof value === "string") return value;
  if (!environment || !value[environment])
    throw new ConfigError(
      `provider ID has no binding for environment ${environment ?? "<unspecified>"}`,
    );
  return value[environment];
}

const providerIdSchema = z.strictObject({
  test: z.string().optional(),
  live: z.string().optional(),
  sandbox: z.string().optional(),
});

function parseProviderId(value: JsonValue | undefined): ProviderId {
  return typeof value === "string" ? value : providerIdSchema.parse(asObject(value));
}

const customObjectKindSchema = z.enum(["subscription", "one_time"]);
const taxBehaviorSchema = z.enum(["inclusive", "exclusive", "unspecified"]);
const renewalSchema = z.enum(["replace_previous", "accumulate"]);
const changeEffectiveSchema = z.enum(["immediate", "renewal"]);
const changeProrationSchema = z.enum(["none", "prorated"]);
const changePaymentFailureSchema = z.enum(["prevent_change", "apply_change"]);

function parseProviderReference(value: JsonValue): ProviderReference {
  const raw = asObject(value);
  if (raw.type === "stripe_price" || raw.type === "paddle_price") {
    return { type: raw.type, priceId: parseProviderId(raw.price_id) };
  }
  if (raw.type === "dodo_product") {
    return { type: "dodo_product", productId: parseProviderId(raw.product_id) };
  }
  return {
    type: "custom_object",
    objectKind: customObjectKindSchema.parse(raw.object_kind),
    externalId: parseProviderId(raw.external_id),
  };
}

export function providerExternalId(reference: ProviderReference): ProviderId {
  switch (reference.type) {
    case "stripe_price":
    case "paddle_price":
      return reference.priceId;
    case "dodo_product":
      return reference.productId;
    case "custom_object":
      return reference.externalId;
  }
}

function providerReferenceIsCompatible(
  provider: ProviderDefinition,
  reference: ProviderReference,
): boolean {
  return (
    (provider.type === "stripe" && reference.type === "stripe_price") ||
    (provider.type === "paddle" && reference.type === "paddle_price") ||
    (provider.type === "dodo" && reference.type === "dodo_product") ||
    (provider.type === "custom" && reference.type === "custom_object")
  );
}

function validateCurrency(value: string, path: string): string {
  if (!/^[A-Z]{3}$/.test(value)) {
    semanticError(`${path} must be an uppercase ISO-4217 currency code`);
  }
  return value;
}

function validateIntegerRange(
  value: { minimum: number; maximum: number; default: number },
  path: string,
): void {
  if (
    value.minimum > value.maximum ||
    value.default < value.minimum ||
    value.default > value.maximum
  ) {
    semanticError(`${path} requires minimum <= default <= maximum`);
  }
}

export function parseCommerce(
  value: JsonValue | undefined,
  credits: CreditsConfig,
): CommerceConfig {
  const raw = asObject(value ?? {});
  const providersRaw = asObject(raw.providers ?? {});
  const offersRaw = asObject(raw.offers ?? {});
  validateIdentifiers(providersRaw, "commerce.providers");
  validateIdentifiers(offersRaw, "commerce.offers");

  const providers: CommerceConfig["providers"] = Object.fromEntries(
    Object.entries(providersRaw).map(([key, input]) => {
      const provider = asObject(input);
      const parsedProvider: ProviderDefinition =
        provider.type === "custom"
          ? { type: "custom", adapter: asString(provider.adapter) }
          : { type: z.enum(["stripe", "paddle", "dodo"]).parse(provider.type) };
      return [key, parsedProvider];
    }),
  );

  const offers: Record<string, CommerceOffer> = {};
  const seenProviderObjects = new Map<string, Set<string>>();
  for (const [offerKey, input] of Object.entries(offersRaw)) {
    const offer = asObject(input);
    const references = Object.fromEntries(
      Object.entries(asObject(offer.providers)).map(([providerKey, inputReference]) => {
        const provider = Object.hasOwn(providers, providerKey) ? providers[providerKey] : undefined;
        if (!provider) {
          semanticError(`commerce.offers.${offerKey} references unknown provider`);
        }
        const reference = parseProviderReference(inputReference);
        if (!providerReferenceIsCompatible(provider, reference)) {
          semanticError(`commerce.offers.${offerKey} has incompatible provider reference`);
        }
        const id = providerExternalId(reference);
        const bindings: [string, string][] =
          typeof id === "string" ? [["*", id]] : Object.entries(id);
        for (const [environment, value] of bindings) {
          const key = JSON.stringify([providerKey, value]);
          const environments = seenProviderObjects.get(key) ?? new Set<string>();
          if (
            environments.has(environment) ||
            environments.has("*") ||
            (environment === "*" && environments.size > 0)
          )
            semanticError(
              `duplicate provider object reference ${providerKey}/${environment}/${value}`,
            );
          environments.add(environment);
          seenProviderObjects.set(key, environments);
        }
        return [providerKey, reference];
      }),
    );

    const price = asObject(offer.price);
    const common: OfferCommon = {
      displayName: asString(offer.display_name),
      sortOrder: asInteger(offer.sort_order ?? 0),
      price: {
        amountMinor: asInteger(price.amount_minor),
        currency: validateCurrency(
          asString(price.currency),
          `commerce.offers.${offerKey}.price.currency`,
        ),
        taxBehavior: taxBehaviorSchema.parse(price.tax_behavior ?? "unspecified"),
      },
      providers: references,
    };
    if (offer.description != null) common.description = asString(offer.description);
    if (offer.availability != null) common.availability = parseAvailability(offer.availability);

    if (offer.type === "subscription") {
      const cycleRaw = offer.cycle_grant == null ? undefined : asObject(offer.cycle_grant);
      const cycleGrant =
        cycleRaw == null
          ? undefined
          : {
              amount: storedCredit(
                cycleRaw.amount,
                `commerce.offers.${offerKey}.cycle_grant.amount`,
                true,
              ),
              bucket: asString(cycleRaw.bucket),
              renewal: renewalSchema.parse(cycleRaw.renewal),
              expiry: parseExpiry(
                cycleRaw.expiry ?? { type: "subscription_end" },
                `commerce.offers.${offerKey}.cycle_grant.expiry`,
              ),
            };
      if (cycleGrant != null && !Object.hasOwn(credits.buckets, cycleGrant.bucket)) {
        semanticError(`commerce.offers.${offerKey}.cycle_grant references unknown bucket`);
      }
      const subscriptionOffer: Extract<CommerceOffer, { type: "subscription" }> = {
        ...common,
        type: "subscription",
        plan: asString(offer.plan),
        billingInterval: parseBillingInterval(offer.billing_interval),
      };
      if (offer.trial != null) {
        const trial = parseBillingInterval(offer.trial);
        const providerTypes = Object.keys(references).map((key) => providers[key]?.type);
        if (
          providerTypes.some((type) => type === "stripe" || type === "dodo" || type === "paddle")
        ) {
          if (trial.unit !== "day" && trial.unit !== "week")
            semanticError(
              `commerce.offers.${offerKey}.trial requires day or week units for Stripe, Dodo and Paddle`,
            );
          const days = trial.count * (trial.unit === "week" ? 7 : 1);
          if (
            !Number.isSafeInteger(days) ||
            days < 1 ||
            (providerTypes.includes("stripe") && days > 730) ||
            (providerTypes.includes("dodo") && days > 10000)
          )
            semanticError(
              `commerce.offers.${offerKey}.trial is outside the supported provider range`,
            );
        }
        subscriptionOffer.trial = trial;
      }
      if (cycleGrant != null) subscriptionOffer.cycleGrant = cycleGrant;
      offers[offerKey] = subscriptionOffer;
      continue;
    }

    if (common.price.amountMinor <= 0)
      semanticError(`commerce.offers.${offerKey}.price.amount_minor must be positive for a top-up`);
    const bucket = asString(offer.bucket);
    if (!Object.hasOwn(credits.buckets, bucket)) {
      semanticError(`commerce.offers.${offerKey}.bucket references unknown bucket`);
    }
    const quantityRaw = asObject(offer.quantity ?? {});
    const parsedQuantity = {
      minimum: asInteger(quantityRaw.minimum ?? 1),
      maximum: asInteger(quantityRaw.maximum ?? 1),
      default: asInteger(quantityRaw.default ?? 1),
    };
    validateIntegerRange(parsedQuantity, `commerce.offers.${offerKey}.quantity`);
    const parsedExpiry =
      offer.expiry == null
        ? undefined
        : parseExpiry(offer.expiry, `commerce.offers.${offerKey}.expiry`);
    if (parsedExpiry?.type === "subscription_end") {
      semanticError(`commerce.offers.${offerKey} top-up cannot use subscription_end expiry`);
    }
    const topupOffer: TopupOffer = {
      ...common,
      type: "topup",
      creditsPerUnit: storedCredit(
        offer.credits_per_unit,
        `commerce.offers.${offerKey}.credits_per_unit`,
        true,
      ),
      quantity: parsedQuantity,
      bucket,
      extendsPrevious: z.boolean().parse(offer.extends_previous ?? false),
    };
    if (!Number.isSafeInteger(topupOffer.price.amountMinor * parsedQuantity.maximum))
      semanticError(`commerce.offers.${offerKey} maximum charge exceeds safe integer`);
    // Use exact scaled integers: decimal.js multiplication uses a configurable precision.
    const scaledCredits = BigInt(topupOffer.creditsPerUnit.toFixed(6).replace(".", ""));
    if (scaledCredits * BigInt(parsedQuantity.maximum) >= 100000000000000000000n)
      semanticError(`commerce.offers.${offerKey} maximum credits exceed stored credit range`);
    if (parsedExpiry != null) topupOffer.expiry = parsedExpiry;
    offers[offerKey] = topupOffer;
  }

  const subscriptionChanges = parseSubscriptionChanges(raw.subscription_changes);
  const paddle = Object.entries(providers).find(([, provider]) => provider.type === "paddle")?.[0];
  if (paddle && subscriptionChanges)
    for (const [key, policy] of Object.entries(subscriptionChanges)) {
      if (policy.effective === "renewal")
        semanticError(
          `commerce.subscription_changes.${key} cannot use effective: renewal with Paddle provider '${paddle}'; use effective: immediate`,
        );
    }
  const autoRecharge =
    raw.auto_recharge == null ? undefined : parseAutoRecharge(raw.auto_recharge, offers);
  const result: CommerceConfig = {
    providers,
    offers,
  };
  if (subscriptionChanges != null) result.subscriptionChanges = subscriptionChanges;
  if (autoRecharge != null) result.autoRecharge = autoRecharge;
  return result;
}

const SUBSCRIPTION_CHANGE_CLASSIFICATIONS = [
  "upgrade",
  "downgrade",
  "lateral",
  "cadence_change",
] as const satisfies readonly SubscriptionChangeClassification[];

function parseSubscriptionChanges(
  value: JsonValue | undefined,
): CommerceConfig["subscriptionChanges"] | undefined {
  if (value == null) return undefined;
  const raw = asObject(value);
  const result: Partial<Record<SubscriptionChangeClassification, SubscriptionChangePolicy>> = {};
  for (const classification of SUBSCRIPTION_CHANGE_CLASSIFICATIONS) {
    if (raw[classification] == null) continue;
    const policy = asObject(raw[classification]);
    result[classification] = {
      effective: changeEffectiveSchema.parse(policy.effective),
      proration: changeProrationSchema.parse(policy.proration),
      paymentFailure: changePaymentFailureSchema.parse(policy.payment_failure ?? "prevent_change"),
    };
  }
  return result;
}

function parseAutoRecharge(
  value: JsonValue,
  offers: Record<string, CommerceOffer>,
): AutoRechargeGuardrails {
  const auto = asObject(value);
  const threshold = asObject(auto.balance_below);
  const quantity = asObject(auto.quantity);
  const limits = asObject(auto.limits);
  const eligibleTopups = asStringArray(
    auto.eligible_topups,
    "commerce.auto_recharge.eligible_topups",
  );
  const parsedQuantity = {
    minimum: asInteger(quantity.minimum),
    maximum: asInteger(quantity.maximum),
    default: asInteger(quantity.default),
  };
  validateIntegerRange(parsedQuantity, "commerce.auto_recharge.quantity");
  const parsedMinimum = storedCredit(
    threshold.minimum,
    "commerce.auto_recharge.balance_below.minimum",
  );
  const parsedMaximum = storedCredit(
    threshold.maximum,
    "commerce.auto_recharge.balance_below.maximum",
  );
  const parsedDefault = storedCredit(
    threshold.default,
    "commerce.auto_recharge.balance_below.default",
  );
  if (
    parsedMinimum.gt(parsedMaximum) ||
    parsedDefault.lt(parsedMinimum) ||
    parsedDefault.gt(parsedMaximum)
  ) {
    semanticError("commerce.auto_recharge.balance_below requires minimum <= default <= maximum");
  }
  const currencies = new Set<string>();
  for (const key of eligibleTopups) {
    const offer = Object.hasOwn(offers, key) ? offers[key] : undefined;
    if (offer?.type !== "topup") {
      semanticError(`commerce.auto_recharge references non-top-up offer '${key}'`);
    }
    currencies.add(offer.price.currency);
    if (
      parsedQuantity.minimum < offer.quantity.minimum ||
      parsedQuantity.maximum > offer.quantity.maximum
    ) {
      semanticError(`commerce.auto_recharge.quantity must fit commerce.offers.${key}.quantity`);
    }
    if (!Number.isSafeInteger(offer.price.amountMinor * parsedQuantity.maximum))
      semanticError(`commerce.auto_recharge maximum charge exceeds safe integer for '${key}'`);
  }
  if (currencies.size !== 1) {
    semanticError("commerce.auto_recharge eligible top-ups must use one currency");
  }
  const window = parseWindow(limits.window, "commerce.auto_recharge.limits.window");
  if (window.type !== "calendar" && window.type !== "rolling") {
    semanticError("commerce.auto_recharge.limits.window must be calendar or rolling");
  }
  const cooldown = parseDuration(limits.cooldown);
  const multiplier = {
    second: 1,
    minute: 60,
    hour: 3600,
    day: 86400,
    week: 604800,
  }[cooldown.unit];
  if (cooldown.count * multiplier > 2147483647) {
    semanticError("commerce.auto_recharge.limits.cooldown exceeds the stored seconds range");
  }
  return {
    eligibleTopups,
    balanceBelow: {
      minimum: parsedMinimum,
      maximum: parsedMaximum,
      default: parsedDefault,
    },
    quantity: parsedQuantity,
    limits: {
      maxPurchases: asInteger(limits.max_purchases),
      window,
      cooldown,
      maxConsecutiveFailures: asInteger(limits.max_consecutive_failures ?? 3),
    },
  };
}
