"use client";

import { useQuery, type QueryKey } from "@tanstack/react-query";
import type { ZodType } from "zod";
import type { EntitlementSnapshot } from "./entitlements.js";

export type EntitlementSource<T extends EntitlementSnapshot> =
  | { queryFn: (signal: AbortSignal) => Promise<T> }
  | { endpoint: string; schema: ZodType<T> };

export interface EntitlementQuery {
  /** Stable account identifier, including the tenant when switching tenants is possible. */
  subject: string | null;
  enabled?: boolean;
  staleTime?: number;
  refetchInterval?: number | false;
  refetchOnWindowFocus?: boolean;
}

/** Bind a typed client once. Both hooks share one cache entry per account. */
export function createEntitlementHooks<T extends EntitlementSnapshot>(
  source: EntitlementSource<T> & { queryKey?: QueryKey },
) {
  const queryKey = source.queryKey ?? [
    "bursar",
    "entitlements",
    "endpoint" in source ? source.endpoint : "client",
  ];
  async function load(signal: AbortSignal) {
    if ("queryFn" in source) return source.queryFn(signal);
    const response = await fetch(source.endpoint, { signal, cache: "no-store" });
    if (!response.ok) throw new Error(`Entitlements request failed (${response.status})`);
    return source.schema.parse(await response.json());
  }

  function useSnapshot<S>(options: EntitlementQuery, select: (snapshot: T) => S) {
    const { subject, enabled, ...settings } = options;
    return useQuery({
      ...settings,
      queryKey: [...queryKey, subject],
      // A host's keepPreviousData default must never carry access across accounts.
      placeholderData: undefined,
      enabled: enabled ?? Boolean(subject),
      queryFn: ({ signal }) => load(signal),
      select,
    });
  }

  function useEntitlements(options: EntitlementQuery) {
    return useSnapshot(options, (snapshot) => snapshot);
  }

  function useEntitlement<K extends keyof T["features"] & string>(
    key: K,
    options: EntitlementQuery,
  ) {
    return useSnapshot(options, (snapshot): T["features"][K] | undefined => {
      // Throwing from select retains the last selected value in QueryObserver.
      const features: T["features"] = snapshot.features;
      return Object.hasOwn(features, key) ? features[key] : undefined;
    });
  }
  return { queryKey, useEntitlements, useEntitlement };
}

export { useCheckoutPolling } from "./checkout-polling.js";
export type {
  CheckoutPollingOptions,
  CheckoutPollingOutcome,
  CheckoutPollingState,
  CheckoutPollingSummary,
} from "./checkout-polling.js";
