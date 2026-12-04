import { Decimal } from "decimal.js";
import { z } from "zod";

import type { CostBreakdown } from "./breakdown.js";
import {
  canonicalParsedBursarConfigDict,
  loadConfigFromDict,
  type BursarConfigData,
  type Charge,
  type DimensionMatcher,
  type OperationPricing,
  type ParsedBursarConfig,
  type PriceRule,
} from "./config.js";
import { ConfigError } from "./errors.js";
import type { ProviderEnvironment } from "./providers/environment.js";
import { evaluateExpression, quantizeMoney } from "./expr.js";
import { PricingDecimal, isDecimalValue, pricingDecimal } from "./pricing-decimal.js";
import type { UsageMetrics } from "./metrics.js";

type DimensionValue = string | Decimal | boolean;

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
  constructor(private readonly config: ParsedBursarConfig) {}

  static fromDict<T extends object>(data: T, environment?: ProviderEnvironment): PricingEngine {
    return new PricingEngine(loadConfigFromDict(data, environment));
  }

  get pricingSchema(): BursarConfigData {
    return canonicalParsedBursarConfigDict(this.config);
  }

  /** Whether the operation declares a named usage measure. */
  hasMeasure(operation: string, measure: string): boolean {
    return Object.hasOwn(this.config.pricing?.operations[operation]?.measures ?? {}, measure);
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
    const unknownMeasures = Object.keys(measuresInput).filter(
      (key) => !Object.hasOwn(operation.measures, key),
    );
    const unknownDimensions = Object.keys(dimensionsInput).filter(
      (key) => !Object.hasOwn(operation.dimensions, key),
    );
    if (unknownMeasures.length)
      throw new ConfigError(
        `operation '${metrics.operation}' received undeclared measures ${unknownMeasures.join(", ")}`,
      );
    if (unknownDimensions.length)
      throw new ConfigError(
        `operation '${metrics.operation}' received undeclared dimensions ${unknownDimensions.join(", ")}`,
      );

    const dimensions: Record<string, DimensionValue> = {};
    for (const [name, definition] of Object.entries(operation.dimensions)) {
      const input = Object.hasOwn(dimensionsInput, name) ? dimensionsInput[name] : undefined;
      if (input == null) {
        if (definition.required)
          throw new ConfigError(`operation '${metrics.operation}' requires dimension '${name}'`);
        continue;
      }
      if (definition.type === "string") {
        const parsed = z.string().safeParse(input);
        if (!parsed.success) throw new ConfigError(`dimension '${name}' must be string`);
        dimensions[name] = parsed.data;
      } else if (definition.type === "boolean") {
        const parsed = z.boolean().safeParse(input);
        if (!parsed.success) throw new ConfigError(`dimension '${name}' must be boolean`);
        dimensions[name] = parsed.data;
      } else {
        let numeric: Decimal;
        if (isDecimalValue(input)) {
          numeric = pricingDecimal(input);
        } else {
          const parsed = z.union([z.string(), z.number(), z.bigint()]).safeParse(input);
          if (!parsed.success) throw new ConfigError(`dimension '${name}' must be number`);
          numeric = usageDecimal(parsed.data, `dimension '${name}' must be number`);
        }
        if (!numeric.isFinite()) throw new ConfigError(`dimension '${name}' must be finite`);
        dimensions[name] = numeric;
      }
    }

    const measures: Record<string, Decimal> = {};
    for (const [name, definition] of Object.entries(operation.measures)) {
      const input = Object.hasOwn(measuresInput, name) ? measuresInput[name] : undefined;
      if (definition.required && input == null)
        throw new ConfigError(`operation '${metrics.operation}' requires usage measure '${name}'`);
      const value = usageDecimal(input ?? 0, `usage measure '${name}' must be a number`);
      if (!value.isFinite() || value.lt(0))
        throw new ConfigError(`usage measure '${name}' must be finite and non-negative`);
      measures[name] = value;
    }
    const requestedRateCard =
      options != null && "rateCard" in options ? options.rateCard : undefined;
    const cardKey = this.resolveRateCard(requestedRateCard);
    const operationPrice = this.operationPricing(cardKey, metrics.operation);
    const matched = operationPrice.rules.find((rule) => this.matches(rule, dimensions));
    const selected =
      matched?.charge ??
      (operationPrice.unmatched.action === "charge" ? operationPrice.unmatched.charge : undefined);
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
              : z.bigint().safeParse(value).success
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

  private resolveRateCard(requested?: string): string {
    const cards = this.config.pricing!.rateCards;
    if (requested) {
      if (!Object.hasOwn(cards, requested))
        throw new ConfigError(`unknown rate card '${requested}'`);
      return requested;
    }
    const keys = Object.keys(cards);
    const onlyCard = keys[0];
    if (keys.length === 1 && onlyCard !== undefined) return onlyCard;
    throw new ConfigError("rateCard is required when more than one rate card is configured");
  }

  private operationPricing(cardKey: string, operation: string): OperationPricing {
    const cards = this.config.pricing!.rateCards;
    const card = Object.hasOwn(cards, cardKey) ? cards[cardKey] : undefined;
    if (!card) throw new ConfigError(`unknown rate card '${cardKey}'`);
    const operationPrice = Object.hasOwn(card.operations, operation)
      ? card.operations[operation]
      : undefined;
    if (operationPrice) return operationPrice;
    if (!card.extends)
      throw new ConfigError(`rate card '${cardKey}' has no price for operation '${operation}'`);
    return this.operationPricing(card.extends, operation);
  }

  private matches(rule: PriceRule, dimensions: Record<string, DimensionValue>): boolean {
    return Object.entries(rule.when).every(([name, matcher]) =>
      this.matchesOne(matcher, dimensions[name]),
    );
  }

  private matchesOne(matcher: DimensionMatcher, value: DimensionValue | undefined): boolean {
    if (value == null) return false;
    if (matcher.op === "eq") return this.scalarEquals(value, matcher.value);
    if (matcher.op === "in")
      return matcher.values.some((candidate) => this.scalarEquals(value, candidate));
    if (matcher.op === "not_in")
      return !matcher.values.some((candidate) => this.scalarEquals(value, candidate));
    if (matcher.op === "prefix") {
      const parsed = z.string().safeParse(value);
      return parsed.success && parsed.data.startsWith(matcher.value);
    }
    if (matcher.op !== "range" || !(value instanceof Decimal)) return false;
    if (matcher.gt && !value.gt(matcher.gt)) return false;
    if (matcher.gte && !value.gte(matcher.gte)) return false;
    if (matcher.lt && !value.lt(matcher.lt)) return false;
    if (matcher.lte && !value.lte(matcher.lte)) return false;
    return true;
  }

  private scalarEquals(left: DimensionValue, right: string | Decimal | boolean): boolean {
    if (left instanceof Decimal || right instanceof Decimal) {
      const leftValue =
        left instanceof Decimal
          ? { success: true as const, data: left }
          : z.union([z.string(), z.number(), z.bigint()]).safeParse(left);
      const rightValue =
        right instanceof Decimal
          ? { success: true as const, data: right }
          : z.union([z.string(), z.number(), z.bigint()]).safeParse(right);
      if (!leftValue.success || !rightValue.success) return false;
      try {
        return pricingDecimal(leftValue.data).eq(pricingDecimal(rightValue.data));
      } catch {
        return false;
      }
    }
    return left === right;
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
