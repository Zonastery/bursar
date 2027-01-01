import type { ParsedBursarConfig } from "./types.js";
import { ConfigError } from "../errors.js";

export interface Exposure {
  name: string;
  source: string;
  kind: "operation" | "boolean" | "capacity";
}

/** Only explicitly exposed keys can cross the learner API boundary. */
export function discoverEntitlements(config: ParsedBursarConfig): Exposure[] {
  const exposures = new Map<string, Exposure>();
  function add(source: string, kind: Exposure["kind"], expose?: string | boolean) {
    if (!expose) return;
    const name = expose === true ? source : expose;
    if (exposures.has(name)) throw new ConfigError(`duplicate public entitlement '${name}'`);
    exposures.set(name, { source, name, kind });
  }
  for (const [key, op] of Object.entries(config.pricing?.operations ?? {})) {
    add(key, "operation", op.expose);
  }
  for (const [key, feature] of Object.entries(config.entitlements.features)) {
    if (feature.type === "boolean") add(key, "boolean", feature.expose);
    if (feature.type === "integer" && feature.expose) add(key, "capacity", feature.expose.as);
  }
  return [...exposures.values()];
}
