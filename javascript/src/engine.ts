import { Decimal } from "decimal.js";
import { z } from "zod";

import type { CostBreakdown } from "./breakdown.js";
import {
  canonicalParsedBursarConfigDict,
  loadConfigFromDict,
  type CanonicalBursarConfigData,
  type Charge,
  type DimensionMatcher,
  type MatcherScalar,
  type PricingConfig,
  type ParsedBursarConfig,
  type PriceRule,
} from "./config.js";
import { discoverEntitlements, type Exposure } from "./config/exposures.js";
import { resolveOperationPricing } from "./config/parse-pricing.js";
import { ConfigError } from "./errors.js";
import type { ProviderEnvironment } from "./providers/environment.js";
import { evaluateExpression, quantizeMoney } from "./expr.js";
import { PricingDecimal, isDecimalValue, pricingDecimal } from "./pricing-decimal.js";
import type { UsageMetrics } from "./metrics.js";

const stringDimension = z.string();
const booleanDimension = z.boolean();
const numericDimension = z.union([z.string(), z.number(), z.bigint()]);
const bigintDimension = z.bigint();

function resolveRateCard(pricing: PricingConfig, requested?: string): string {
  if (requested) return requested;
  if (Object.hasOwn(pricing.rateCards, "standard")) return "standard";
  const keys = Object.keys(pricing.rateCards);
  if (keys.length === 1 && keys[0] !== undefined) return keys[0];
  throw new ConfigError("rateCard is required when more than one rate card is configured");
}

// Both the catalog parser and the usage validator normalize numeric dimensions to Decimal.
function scalarEquals(left: MatcherScalar, right: MatcherScalar): boolean {
  return left instanceof Decimal && right instanceof Decimal ? left.eq(right) : left === right;
}

function usageDecimal(value: Decimal.Value, message: string): Decimal {
  try {
    return pricingDecimal(value);
  } catch {
    throw new ConfigError(message);
  }
}

function requiredMeasure(measures: Record<string, Decimal>, name: string): Decimal {
  const measure = measures[name];
  if (measure === undefined) {
    throw new ConfigError(`price charge references missing usage measure '${name}'`);
  }
  return measure;
}

export class PricingEngine {
  private readonly exposures;
  constructor(private readonly config: ParsedBursarConfig) {
    this.exposures = discoverEntitlements(config);
  }

  private supportsExposure(item: Exposure): boolean {
    if (item.kind === "operation")
      return Object.hasOwn(this.config.pricing?.operations ?? {}, item.source);
    const feature = Object.hasOwn(this.config.entitlements.features, item.source)
      ? this.config.entitlements.features[item.source]
      : undefined;
    return feature?.type === (item.kind === "capacity" ? "integer" : "boolean");
  }

  /** Use the assigned revision's plan. A plan denying all operations needs no rate card. */
  entitlementDescriptors(planKey: string, only?: string, exposureSource: PricingEngine = this) {
    const plan = this.config.plans[planKey];
    if (!plan) throw new ConfigError(`Unknown plan '${planKey}' in assigned catalog`);
    const pricing = this.config.pricing;
    const exposures = exposureSource.exposures;
    const items = only === undefined ? exposures : exposures.filter(({ name }) => name === only);
    return items.map((item) => {
      const supported = this.supportsExposure(item);
      const variable = { ...item, metrics: undefined, supported };
      if (!supported) return variable;
      if (item.kind !== "operation" || !pricing) return variable;
      const access = plan.allowedOperations;
      // Leave denied operations unpriced. The admission preview supplies the denial reason.
      if (access !== "all" && (access === "none" || !access.includes(item.source))) return variable;
      const operation = pricing.operations[item.source]!;
      const price = resolveOperationPricing(
        pricing,
        resolveRateCard(pricing, plan.rateCard),
        item.source,
      );
      if (
        price?.charge?.type !== "flat" ||
        price.rules.length ||
        Object.values(operation.dimensions).some((dimension) => dimension.required)
      )
        return variable;
      // The quota calculation must see the same defaults that the pricing engine will charge.
      const measures: Record<string, string> = {};
      for (const [key, measure] of Object.entries(operation.measures)) {
        if (measure.default == null) return variable;
        measures[key] = measure.default.toFixed();
      }
      return { ...item, metrics: { measures }, supported };
    });
  }

  static fromDict<T extends object>(data: T, environment?: ProviderEnvironment): PricingEngine {
    return new PricingEngine(loadConfigFromDict(data, environment));
  }

  get pricingSchema(): CanonicalBursarConfigData {
    return canonicalParsedBursarConfigDict(this.config);
  }

  calculate(
    metrics: UsageMetrics,
    options: { rateCard?: string } | Record<string, string> | null = {},
  ): CostBreakdown {
    const pricing = this.config.pricing;
    if (!pricing) throw new ConfigError("usage pricing not configured");
    const operation = Object.hasOwn(pricing.operations, metrics.operation)
      ? pricing.operations[metrics.operation]
      : undefined;
    if (!operation) throw new ConfigError(`unknown usage operation '${metrics.operation}'`);
    const measuresInput = metrics.measures ?? {};
    const dimensionsInput = metrics.dimensions ?? {};
    const dimensions: Record<string, MatcherScalar> = {};
    for (const [name, definition] of Object.entries(operation.dimensions)) {
      const input = Object.hasOwn(dimensionsInput, name) ? dimensionsInput[name] : undefined;
      if (input == null) {
        if (definition.required)
          throw new ConfigError(`operation '${metrics.operation}' requires dimension '${name}'`);
        continue;
      }
      if (definition.type === "string") {
        const parsed = stringDimension.safeParse(input);
        if (!parsed.success) throw new ConfigError(`dimension '${name}' must be string`);
        dimensions[name] = parsed.data;
      } else if (definition.type === "boolean") {
        const parsed = booleanDimension.safeParse(input);
        if (!parsed.success) throw new ConfigError(`dimension '${name}' must be boolean`);
        dimensions[name] = parsed.data;
      } else {
        let numeric: Decimal;
        if (isDecimalValue(input)) {
          numeric = pricingDecimal(input);
        } else {
          const parsed = numericDimension.safeParse(input);
          if (!parsed.success) throw new ConfigError(`dimension '${name}' must be number`);
          numeric = usageDecimal(parsed.data, `dimension '${name}' must be number`);
        }
        if (!numeric.isFinite()) throw new ConfigError(`dimension '${name}' must be finite`);
        dimensions[name] = numeric;
      }
    }

    const measures: Record<string, Decimal> = {};
    for (const [name, input] of Object.entries(measuresInput)) {
      const value = usageDecimal(input, `usage measure '${name}' must be a number`);
      if (!value.isFinite() || value.lt(0))
        throw new ConfigError(`usage measure '${name}' must be finite and non-negative`);
      measures[name] = value;
    }
    for (const [name, definition] of Object.entries(operation.measures)) {
      const input = Object.hasOwn(measuresInput, name) ? measuresInput[name] : undefined;
      if (input == null && definition.default == null)
        throw new ConfigError(`operation '${metrics.operation}' requires usage measure '${name}'`);
      const value = usageDecimal(
        input ?? definition.default!,
        `usage measure '${name}' must be a number`,
      );
      if (!value.isFinite() || value.lt(0))
        throw new ConfigError(`usage measure '${name}' must be finite and non-negative`);
      measures[name] = value;
    }
    const cardKey = resolveRateCard(pricing, options?.rateCard);
    const operationPrice = resolveOperationPricing(pricing, cardKey, metrics.operation);
    if (!operationPrice)
      throw new ConfigError(
        `rate card '${cardKey}' has no price for operation '${metrics.operation}'`,
      );
    const matched = operationPrice.rules.find((rule) => this.matches(rule, dimensions));
    const selected = matched?.charge ?? operationPrice.charge;
    if (!selected)
      throw new ConfigError(
        `no price rule matched operation '${metrics.operation}' in rate card '${cardKey}'`,
      );
    const value = this.evaluateCharge(selected, measures);
    if (!value.isFinite() || value.lt(0))
      throw new ConfigError(
        `price charge for '${metrics.operation}' produced a negative or non-finite credit cost`,
      );
    const total = quantizeMoney(value);
    return {
      total,
      breakdown: {
        operation: metrics.operation,
        rateCard: cardKey,
        chargeType: selected.type,
        measures: Object.fromEntries(
          Object.entries(measures).map(([key, amount]) => [key, amount.toString()]),
        ),
        dimensions: Object.fromEntries(
          Object.entries(dimensionsInput).map(([key, value]) => [
            key,
            isDecimalValue(value)
              ? value.toString()
              : bigintDimension.safeParse(value).success
                ? String(value)
                : value,
          ]),
        ),
      },
    };
  }

  calculateBatch(metrics: UsageMetrics[], options: { rateCard?: string } = {}): CostBreakdown[] {
    return metrics.map((item) => this.calculate(item, options));
  }

  getRateCardForPlan(planId: string | null | undefined): string | undefined {
    if (!planId) return undefined;
    return this.config.plans[planId]?.rateCard;
  }

  private matches(rule: PriceRule, dimensions: Record<string, MatcherScalar>): boolean {
    return Object.entries(rule.when).every(([name, matcher]) =>
      this.matchesOne(matcher, dimensions[name]),
    );
  }

  private matchesOne(matcher: DimensionMatcher, value: MatcherScalar | undefined): boolean {
    if (value == null) return false;
    if (matcher.op === "eq") return scalarEquals(value, matcher.value);
    if (matcher.op === "in" || matcher.op === "not_in") {
      const found = matcher.values.some((candidate) => scalarEquals(value, candidate));
      return matcher.op === "in" ? found : !found;
    }
    if (matcher.op === "prefix") {
      const parsed = stringDimension.safeParse(value);
      return parsed.success && parsed.data.startsWith(matcher.value);
    }
    if (matcher.op !== "range" || !(value instanceof Decimal)) return false;
    if (matcher.gt && !value.gt(matcher.gt)) return false;
    if (matcher.gte && !value.gte(matcher.gte)) return false;
    if (matcher.lt && !value.lt(matcher.lt)) return false;
    if (matcher.lte && !value.lte(matcher.lte)) return false;
    return true;
  }

  private evaluateCharge(charge: Charge, measures: Record<string, Decimal>): Decimal {
    if (charge.type === "flat") return pricingDecimal(charge.amount);
    if (charge.type === "per_unit")
      return requiredMeasure(measures, charge.measure)
        .mul(pricingDecimal(charge.rate))
        .div(pricingDecimal(charge.unitSize));
    if (charge.type === "package") {
      const packages = requiredMeasure(measures, charge.measure).div(pricingDecimal(charge.units));
      const rounded =
        charge.rounding === "ceil"
          ? packages.ceil()
          : charge.rounding === "floor"
            ? packages.floor()
            : packages.toDecimalPlaces(0, Decimal.ROUND_HALF_UP);
      return rounded.mul(pricingDecimal(charge.amount));
    }
    if (charge.type === "graduated") {
      let remaining = requiredMeasure(measures, charge.measure);
      let previous = new PricingDecimal(0);
      let total = new PricingDecimal(0);
      for (const tier of charge.tiers) {
        const units =
          tier.upTo == null
            ? remaining
            : PricingDecimal.min(remaining, pricingDecimal(tier.upTo).sub(previous));
        if (units.isPositive()) {
          total = total.add(units.mul(pricingDecimal(tier.rate)));
          remaining = remaining.sub(units);
        }
        if (!remaining.isPositive()) break;
        if (tier.upTo != null) previous = pricingDecimal(tier.upTo);
      }
      return total;
    }
    if (charge.type === "volume") {
      const value = requiredMeasure(measures, charge.measure);
      const tier =
        charge.tiers.find((candidate) => candidate.upTo == null || value.lte(candidate.upTo)) ??
        charge.tiers.at(-1);
      if (!tier) throw new ConfigError("volume charge requires at least one tier");
      return value.mul(pricingDecimal(tier.rate));
    }
    if (charge.type === "expression") return evaluateExpression(charge.formula, measures);
    if (charge.type === "sum")
      return PricingDecimal.sum(
        ...charge.components.map((component) => this.evaluateCharge(component, measures)),
      );
    throw new ConfigError("unsupported charge type");
  }
}
