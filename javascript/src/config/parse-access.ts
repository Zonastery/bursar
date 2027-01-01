import { z } from "zod";
import {
  asBoolean,
  asInteger,
  asObject,
  asString,
  asStringArray,
  semanticError,
  validateIdentifiers,
} from "./parse-utils.js";
import type { JsonValue } from "../shared/json.js";
import type { EntitlementsConfig, FeatureDefinition } from "./types.js";

function parseFeatureDefinition(value: JsonValue, path: string): FeatureDefinition {
  const feature = asObject(value);
  const type = asString(feature.type, `${path}.type`);
  switch (type) {
    case "boolean": {
      const result: Extract<FeatureDefinition, { type: "boolean" }> = {
        type,
        default: asBoolean(feature.default, `${path}.default`),
      };
      if (feature.expose != null)
        result.expose = z.union([z.boolean(), z.string()]).parse(feature.expose);
      return result;
    }
    case "enum": {
      const values = asStringArray(feature.values, `${path}.values`);
      if (new Set(values).size !== values.length) semanticError(`${path}.values must be unique`);
      const defaultValue = asString(feature.default, `${path}.default`);
      if (!values.includes(defaultValue)) semanticError(`${path}.default must be one of values`);
      return { type, values, default: defaultValue };
    }
    case "integer": {
      const defaultValue = asInteger(feature.default, `${path}.default`);
      const minimum = feature.minimum == null ? undefined : asInteger(feature.minimum);
      const maximum = feature.maximum == null ? undefined : asInteger(feature.maximum);
      if (minimum != null && maximum != null && minimum > maximum) {
        semanticError(`${path}.minimum cannot exceed maximum`);
      }
      if (minimum != null && defaultValue < minimum)
        semanticError(`${path}.default is below minimum`);
      if (maximum != null && defaultValue > maximum) {
        semanticError(`${path}.default exceeds maximum`);
      }
      const result: Extract<FeatureDefinition, { type: "integer" }> = {
        type,
        default: defaultValue,
      };
      if (feature.expose != null)
        result.expose = z
          .union([z.literal(false), z.object({ as: z.string(), kind: z.literal("capacity") })])
          .parse(feature.expose);
      if (result.expose && defaultValue < 0)
        semanticError(`${path} capacity default must be nonnegative`);
      if (minimum != null) result.minimum = minimum;
      if (maximum != null) result.maximum = maximum;
      return result;
    }
    case "string": {
      const defaultValue = asString(feature.default, `${path}.default`);
      const pattern =
        feature.pattern == null ? undefined : asString(feature.pattern, `${path}.pattern`);
      if (pattern != null) {
        let expression: RegExp;
        try {
          expression = new RegExp(pattern);
        } catch {
          semanticError(`${path}.pattern must be a valid regular expression`);
        }
        if (!expression.test(defaultValue)) semanticError(`${path}.default must match pattern`);
      }
      return pattern == null
        ? { type, default: defaultValue }
        : { type, default: defaultValue, pattern };
    }
    default:
      semanticError(`${path}.type must be a supported feature type`);
  }
}

export function parseEntitlements(value: JsonValue | undefined): EntitlementsConfig {
  const raw = asObject(value ?? {});
  const featuresRaw = asObject(raw.features ?? {});
  validateIdentifiers(featuresRaw, "entitlements.features");
  return {
    features: Object.fromEntries(
      Object.entries(featuresRaw).map(([key, input]) => [
        key,
        parseFeatureDefinition(input, `entitlements.features.${key}`),
      ]),
    ),
  };
}
