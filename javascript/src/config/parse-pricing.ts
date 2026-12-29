import { validateExpression } from "../expr.js";
import { z } from "zod";
import {
  asArray,
  asBoolean,
  asDecimal,
  asObject,
  nonNegativeDecimal,
  positiveDecimal,
  asString,
  identifier,
  semanticError,
  validateIdentifiers,
} from "./parse-utils.js";
import type { JsonValue } from "../shared/json.js";
import type {
  Charge,
  DimensionDefinition,
  DimensionMatcher,
  GraduatedTier,
  MatcherScalar,
  OperationDefinition,
  OperationPricing,
  PricingConfig,
  RateCard,
} from "./types.js";

const roundingSchema = z.enum(["ceil", "floor", "nearest"]);
const dimensionTypeSchema = z.enum(["string", "number", "boolean"]);

function parseMatcherScalar(
  value: JsonValue | undefined,
  definition: DimensionDefinition,
  path: string,
): MatcherScalar {
  if (definition.type === "boolean") {
    const parsed = z.boolean().safeParse(value);
    if (!parsed.success) semanticError(`${path} matcher values must be booleans`);
    return parsed.data;
  }
  if (definition.type === "number") {
    const parsed = z.union([z.number(), z.string()]).safeParse(value);
    if (!parsed.success) semanticError(`${path} matcher values must be decimal strings or numbers`);
    return asDecimal(parsed.data, path);
  }
  const parsed = z.string().safeParse(value);
  if (!parsed.success) semanticError(`${path} matcher values must be strings`);
  return parsed.data;
}

function parseMatcher(
  value: JsonValue,
  definition: DimensionDefinition,
  path: string,
): DimensionMatcher {
  const raw = asObject(value);
  switch (raw.op) {
    case "in":
    case "not_in":
      return {
        op: raw.op,
        values: asArray(raw.values, `${path}.values`).map((item) =>
          parseMatcherScalar(item, definition, path),
        ),
      };
    case "prefix":
      if (definition.type !== "string") {
        semanticError(`${path} prefix matcher requires a string dimension`);
      }
      return { op: "prefix", value: asString(raw.value) };
    case "range": {
      if (definition.type !== "number") {
        semanticError(`${path} range matcher requires a number dimension`);
      }
      const parsed: Extract<DimensionMatcher, { op: "range" }> = {
        op: "range",
      };
      if (raw.gt != null) parsed.gt = asDecimal(raw.gt);
      if (raw.gte != null) parsed.gte = asDecimal(raw.gte);
      if (raw.lt != null) parsed.lt = asDecimal(raw.lt);
      if (raw.lte != null) parsed.lte = asDecimal(raw.lte);
      if (parsed.gt == null && parsed.gte == null && parsed.lt == null && parsed.lte == null) {
        semanticError(`${path} range matcher requires at least one bound`);
      }
      if (parsed.gt != null && parsed.gte != null) {
        semanticError(`${path} range matcher cannot combine gt and gte`);
      }
      if (parsed.lt != null && parsed.lte != null) {
        semanticError(`${path} range matcher cannot combine lt and lte`);
      }
      const lower = parsed.gt ?? parsed.gte;
      const upper = parsed.lt ?? parsed.lte;
      if (lower != null && upper != null && lower.gte(upper)) {
        semanticError(`${path} range matcher lower bound must be less than upper bound`);
      }
      return parsed;
    }
    default:
      return {
        op: "eq",
        value: parseMatcherScalar(raw.value, definition, path),
      };
  }
}

function parseTiers(value: JsonValue | undefined, path: string): GraduatedTier[] {
  const tiers = asArray(value, "pricing.tiers").map((item, index) => {
    const tier = asObject(item);
    const parsedTier: GraduatedTier = {
      rate: nonNegativeDecimal(tier.rate, `${path}[${index}].rate`),
    };
    if (tier.up_to != null)
      parsedTier.upTo = positiveDecimal(tier.up_to, `${path}[${index}].up_to`);
    return parsedTier;
  });
  if (tiers.at(-1)?.upTo != null || tiers.slice(0, -1).some((tier) => tier.upTo == null)) {
    semanticError("graduated and volume tiers must end with exactly one open-ended tier");
  }
  let previous: GraduatedTier["upTo"];
  for (const { upTo } of tiers) {
    if (upTo != null && previous != null && upTo.lte(previous))
      semanticError("graduated and volume tier bounds must be strictly increasing");
    previous = upTo;
  }
  return tiers;
}

function parseCharge(value: JsonValue | undefined, path: string): Charge {
  const raw = asObject(value, path);
  switch (raw.type) {
    case "flat":
      return {
        type: "flat",
        amount: nonNegativeDecimal(raw.amount, `${path}.amount`),
      };
    case "per_unit":
      return {
        type: "per_unit",
        measure: asString(raw.measure),
        rate: nonNegativeDecimal(raw.rate, `${path}.rate`),
        unitSize: positiveDecimal(raw.unit_size ?? 1, `${path}.unit_size`),
      };
    case "package":
      return {
        type: "package",
        measure: asString(raw.measure),
        units: positiveDecimal(raw.units, `${path}.units`),
        amount: nonNegativeDecimal(raw.amount, `${path}.amount`),
        rounding: roundingSchema.parse(raw.rounding ?? "ceil"),
      };
    case "graduated":
    case "volume":
      return {
        type: raw.type,
        measure: asString(raw.measure),
        tiers: parseTiers(raw.tiers, `${path}.tiers`),
      };
    case "expression":
      return { type: "expression", formula: asString(raw.formula) };
    case "sum":
      return {
        type: "sum",
        components: asArray(raw.components, "pricing.sum.components").map((component, index) =>
          parseCharge(component, `${path}.components[${index}]`),
        ),
      };
    default:
      return semanticError(`unsupported charge type '${asString(raw.type)}'`);
  }
}

function validateCharge(
  charge: Charge,
  definition: OperationDefinition,
  operationKey: string,
): void {
  const unknown = new Set<string>();
  const formulas: string[] = [];
  function visit(current: Charge): void {
    if (current.type === "sum") current.components.forEach(visit);
    else if (current.type === "expression") formulas.push(current.formula);
    else if ("measure" in current && !Object.hasOwn(definition.measures, current.measure))
      unknown.add(current.measure);
  }
  visit(charge);
  if (unknown.size) {
    semanticError(
      `pricing for operation '${operationKey}' references undeclared measures ${[...unknown].join(", ")}`,
    );
  }
  if (!formulas.length) return;
  const measures = new Set(Object.keys(definition.measures));
  for (const formula of formulas) validateExpression(formula, measures);
}

function validateRateCardInheritance(rateCards: Record<string, RateCard>): void {
  const visiting = new Set<string>();
  const visited = new Set<string>();
  const visit = (key: string): void => {
    if (visiting.has(key)) semanticError(`pricing rate-card inheritance cycle includes '${key}'`);
    if (visited.has(key)) return;
    const card = Object.hasOwn(rateCards, key) ? rateCards[key] : undefined;
    if (!card) semanticError(`unknown rate card '${key}'`);
    visiting.add(key);
    if (card.extends) visit(card.extends);
    visiting.delete(key);
    visited.add(key);
  };
  Object.keys(rateCards).forEach(visit);
}

export function parsePricing(value: JsonValue): PricingConfig {
  const raw = asObject(value);
  const operationsRaw = asObject(raw.operations);
  const cardsRaw = asObject(raw.rate_cards);
  validateIdentifiers(operationsRaw, "pricing.operations");
  validateIdentifiers(cardsRaw, "pricing.rate_cards");
  if (Object.keys(operationsRaw).length === 0) {
    semanticError("pricing.operations must not be empty");
  }
  if (Object.keys(cardsRaw).length === 0) {
    semanticError("pricing.rate_cards must not be empty");
  }

  const operations: Record<string, OperationDefinition> = {};
  for (const [operationKey, input] of Object.entries(operationsRaw)) {
    const operation = asObject(input);
    const measuresRaw = asObject(operation.measures ?? {});
    const dimensionsRaw = asObject(operation.dimensions ?? {});
    validateIdentifiers(measuresRaw, `pricing.operations.${operationKey}.measures`);
    validateIdentifiers(dimensionsRaw, `pricing.operations.${operationKey}.dimensions`);
    if (Object.keys(measuresRaw).some((key) => Object.hasOwn(dimensionsRaw, key))) {
      semanticError(`operation '${operationKey}' reuses names as measures and dimensions`);
    }
    operations[operationKey] = {
      measures: Object.fromEntries(
        Object.entries(measuresRaw).map(([key, definition]) => {
          const item = asObject(definition);
          return [
            key,
            {
              unit: identifier(asString(item.unit), `${operationKey}.${key}.unit`),
              required: asBoolean(item.required ?? true),
            },
          ];
        }),
      ),
      dimensions: Object.fromEntries(
        Object.entries(dimensionsRaw).map(([key, definition]) => {
          const item = asObject(definition);
          return [
            key,
            {
              type: dimensionTypeSchema.parse(item.type),
              required: asBoolean(item.required ?? true),
            },
          ];
        }),
      ),
    };
  }

  const rateCards: Record<string, RateCard> = {};
  for (const [cardKey, input] of Object.entries(cardsRaw)) {
    const rawCard = asObject(input);
    const operationPricesRaw = asObject(rawCard.operations ?? {});
    const operationPrices: Record<string, OperationPricing> = {};
    for (const [operationKey, operationInput] of Object.entries(operationPricesRaw)) {
      const definition = Object.hasOwn(operations, operationKey)
        ? operations[operationKey]
        : undefined;
      if (!definition) {
        semanticError(`rate card '${cardKey}' references unknown operation '${operationKey}'`);
      }
      const operationPath = `pricing.rate_cards.${cardKey}.operations.${operationKey}`;
      const operationPriceRaw = asObject(operationInput);
      const checkedCharge = (input: JsonValue | undefined, path: string): Charge => {
        const charge = parseCharge(input, path);
        validateCharge(charge, definition, operationKey);
        return charge;
      };
      const rules = asArray(operationPriceRaw.rules ?? [], "pricing.rules").map(
        (ruleInput, index) => {
          const rulePath = `${operationPath}.rules[${index}]`;
          const ruleRaw = asObject(ruleInput);
          const whenRaw = asObject(ruleRaw.when);
          const unknownDimensions = Object.keys(whenRaw).filter(
            (name) => !Object.hasOwn(definition.dimensions, name),
          );
          if (unknownDimensions.length) {
            semanticError(
              `${rulePath} matches undeclared dimensions ${unknownDimensions.join(", ")}`,
            );
          }
          const parsedCharge = checkedCharge(ruleRaw.charge, `${rulePath}.charge`);
          return {
            when: Object.fromEntries(
              // All own keys were checked against the declared dimensions above.
              Object.entries(whenRaw).map(([key, item]) => [
                key,
                parseMatcher(item, definition.dimensions[key]!, `${rulePath}.when.${key}`),
              ]),
            ),
            charge: parsedCharge,
          };
        },
      );
      const unmatchedRaw = asObject(operationPriceRaw.unmatched);
      const unmatched: OperationPricing["unmatched"] =
        unmatchedRaw.action === "charge"
          ? {
              action: "charge",
              charge: checkedCharge(unmatchedRaw.charge, `${operationPath}.unmatched.charge`),
            }
          : { action: "reject" };
      operationPrices[operationKey] = { rules, unmatched };
    }
    const rateCard: RateCard = { operations: operationPrices };
    if (rawCard.extends != null) rateCard.extends = asString(rawCard.extends);
    rateCards[cardKey] = rateCard;
  }

  validateRateCardInheritance(rateCards);
  return { operations, rateCards };
}

/** Plans and quotes use the nearest card declaring this operation. */
export function resolveOperationPricing(
  pricing: PricingConfig,
  cardKey: string,
  operation: string,
): OperationPricing | undefined {
  const seen = new Set<string>();
  for (let key: string | undefined = cardKey; key != null;) {
    if (seen.has(key)) semanticError(`pricing rate-card inheritance cycle includes '${key}'`);
    seen.add(key);
    const card: RateCard | undefined = Object.hasOwn(pricing.rateCards, key)
      ? pricing.rateCards[key]
      : undefined;
    if (!card) semanticError(`unknown rate card '${key}'`);
    if (Object.hasOwn(card.operations, operation)) return card.operations[operation];
    key = card.extends;
  }
  return undefined;
}
