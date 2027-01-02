"use client";

import { focusManager, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useSyncExternalStore } from "react";
import type { CheckoutStatusResult, CommerceCheckoutStatus } from "./commerce/types.js";

export type CheckoutPollingState = CommerceCheckoutStatus | "timed_out";
export type CheckoutPollingOutcome = Exclude<CheckoutPollingState, "pending">;
export interface CheckoutPollingSummary {
  state: CheckoutPollingOutcome;
  attempts: number;
  failures: number;
  durationMs: number;
}
export interface CheckoutPollingOptions {
  /** Stable tenant-qualified subject; null disables and isolates the query. */
  subject: string | null;
  intent: string | null;
  load: (intent: string, signal: AbortSignal) => Promise<Pick<CheckoutStatusResult, "status">>;
  maxPollMs: number;
  initialDelayMs: number;
  maxDelayMs: number;
  onComplete?: (summary: CheckoutPollingSummary) => void | Promise<void>;
}
interface PollResult {
  state: CheckoutPollingState;
  startedAt: number | null;
  attempts: number;
  failures: number;
}
const initialPoll: PollResult = { state: "pending", startedAt: null, attempts: 0, failures: 0 };
const focusSnapshot = () => focusManager.isFocused();

/** Poll a checkout intent while focused. Wrap consumers in QueryClientProvider. */
export function useCheckoutPolling(options: CheckoutPollingOptions): CheckoutPollingState | null {
  const { subject, intent, load, maxPollMs, initialDelayMs, maxDelayMs, onComplete } = options;
  for (const [name, value] of Object.entries({ maxPollMs, initialDelayMs, maxDelayMs })) {
    if (!Number.isFinite(value) || value < 1 || value > 2_147_483_647)
      throw new RangeError(`${name} must be between 1 and 2147483647 milliseconds`);
  }
  const client = useQueryClient();
  const focused = useSyncExternalStore(focusManager.subscribe, focusSnapshot, () => false);
  const active = Boolean(subject && intent);
  const queryKey = ["bursar", "checkout-polling", subject, intent] as const;
  const query = useQuery({
    queryKey,
    enabled: active && focused,
    initialData: active ? initialPoll : undefined,
    placeholderData: undefined,
    gcTime: 0,
    staleTime: 0,
    retry: false,
    networkMode: "always",
    refetchOnWindowFocus: (query) => query.state.data?.state === "pending",
    queryFn: async ({ signal }): Promise<PollResult> => {
      const previous = client.getQueryData<PollResult>(queryKey) ?? initialPoll;
      if (previous.state !== "pending") return previous;
      const startedAt = previous.startedAt ?? Date.now();
      let { attempts, failures } = previous;
      const finish = (state: CheckoutPollingOutcome): PollResult => {
        const summary = {
          state,
          attempts,
          failures,
          durationMs: Math.max(0, Date.now() - startedAt),
        };
        if (!signal.aborted && onComplete) {
          try {
            void Promise.resolve(onComplete(summary)).catch(() => {});
          } catch {
            /* Instrumentation is advisory. */
          }
        }
        return { state, startedAt, attempts, failures };
      };
      const remaining = startedAt + maxPollMs - Date.now();
      if (remaining <= 0) return finish("timed_out");
      const timeout = new AbortController();
      let timer: ReturnType<typeof setTimeout> | undefined;
      let onAbort: (() => void) | undefined;
      try {
        attempts++;
        client.setQueryData<PollResult>(queryKey, {
          state: "pending",
          startedAt,
          attempts,
          failures,
        });
        const timeoutPromise = new Promise<never>((_, reject) => {
          timer = setTimeout(() => {
            timeout.abort();
            reject(new Error("Checkout polling timed out"));
          }, remaining);
        });
        const abortPromise = new Promise<never>((_, reject) => {
          onAbort = () => reject(signal.reason);
          if (signal.aborted) onAbort();
          else signal.addEventListener("abort", onAbort, { once: true });
        });
        const result = await Promise.race([
          load(intent!, AbortSignal.any([signal, timeout.signal])),
          timeoutPromise,
          abortPromise,
        ]);
        if (signal.aborted) throw signal.reason;
        if (Date.now() >= startedAt + maxPollMs) return finish("timed_out");
        if (result.status !== "pending") return finish(result.status);
      } catch (error) {
        if (signal.aborted) throw error;
        failures++;
      } finally {
        clearTimeout(timer);
        if (onAbort) signal.removeEventListener("abort", onAbort);
      }
      if (timeout.signal.aborted || Date.now() >= startedAt + maxPollMs) return finish("timed_out");
      return { state: "pending", startedAt, attempts, failures };
    },
    refetchInterval: (query) => {
      const poll = query.state.data;
      if (poll?.state !== "pending" || poll.startedAt === null) return false;
      return Math.min(
        initialDelayMs * 2 ** Math.max(0, poll.attempts - 1),
        maxDelayMs,
        Math.max(1, poll.startedAt + maxPollMs - Date.now()),
      );
    },
  });
  useEffect(() => {
    if (active && !focused) void client.cancelQueries({ queryKey, exact: true }, { revert: false });
  }, [active, focused, client, subject, intent]);
  return active ? (query.data?.state ?? "pending") : null;
}
