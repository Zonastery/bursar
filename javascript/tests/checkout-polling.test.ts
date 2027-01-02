// @vitest-environment happy-dom
import {
  QueryClient,
  QueryClientProvider,
  focusManager,
  keepPreviousData,
  onlineManager,
} from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useCheckoutPolling, type CheckoutPollingOptions } from "../src/react.js";

const options = (load: CheckoutPollingOptions["load"]): CheckoutPollingOptions => ({
  subject: "alice",
  intent: "private-intent",
  load,
  maxPollMs: 1000,
  initialDelayMs: 10,
  maxDelayMs: 20,
});
function setup() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, placeholderData: keepPreviousData } },
  });
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client }, children);
  return { client, wrapper };
}
afterEach(() => {
  cleanup();
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
});

describe("checkout polling", () => {
  it("backs off, emits one safe summary, and ignores throwing instrumentation", async () => {
    const load = vi
      .fn<CheckoutPollingOptions["load"]>()
      .mockRejectedValueOnce(new Error("private details"))
      .mockResolvedValueOnce({ status: "succeeded" });
    const complete = vi.fn((_summary: import("../src/react.js").CheckoutPollingSummary) => {
      throw new Error("sink");
    });
    const { wrapper } = setup();
    const hook = renderHook(() => useCheckoutPolling({ ...options(load), onComplete: complete }), {
      wrapper,
    });
    await waitFor(() => expect(hook.result.current).toBe("succeeded"));
    expect(load).toHaveBeenCalledTimes(2);
    expect(complete).toHaveBeenCalledOnce();
    expect(complete.mock.calls[0]?.[0]).toMatchObject({
      state: "succeeded",
      attempts: 2,
      failures: 1,
    });
    expect(JSON.stringify(complete.mock.calls)).not.toContain("private");
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(load).toHaveBeenCalledTimes(2);
  });

  it.each(["failed", "expired"] as const)("stops at terminal %s", async (status) => {
    const load = vi.fn<CheckoutPollingOptions["load"]>().mockResolvedValue({ status });
    const onComplete = vi.fn(async () => {
      throw new Error("async instrumentation failure");
    });
    const { wrapper } = setup();
    const hook = renderHook(() => useCheckoutPolling({ ...options(load), onComplete }), {
      wrapper,
    });
    await waitFor(() => expect(hook.result.current).toBe(status));
    expect(load).toHaveBeenCalledOnce();
    expect(onComplete).toHaveBeenCalledOnce();
  });

  it("uses initialDelayMs for the first retry and doubles the next delay", async () => {
    const timers = vi.spyOn(globalThis, "setInterval");
    const load = vi.fn<CheckoutPollingOptions["load"]>().mockResolvedValue({ status: "pending" });
    const { wrapper } = setup();
    renderHook(() => useCheckoutPolling({ ...options(load), initialDelayMs: 10, maxDelayMs: 20 }), {
      wrapper,
    });
    await waitFor(() => expect(load.mock.calls.length).toBeGreaterThanOrEqual(3));
    expect(timers.mock.calls.some((args) => args[1] === 10)).toBe(true);
    expect(timers.mock.calls.some((args) => args[1] === 20)).toBe(true);
  });

  it("keeps its deadline in control when the browser reports offline", async () => {
    onlineManager.setOnline(false);
    const load = vi.fn<CheckoutPollingOptions["load"]>().mockResolvedValue({ status: "succeeded" });
    const { wrapper } = setup();
    const hook = renderHook(() => useCheckoutPolling(options(load)), { wrapper });
    await waitFor(() => expect(hook.result.current).toBe("succeeded"));
    expect(load).toHaveBeenCalledOnce();
  });

  it("does not start while unfocused", () => {
    focusManager.setFocused(false);
    const load = vi.fn<CheckoutPollingOptions["load"]>();
    const { wrapper } = setup();
    renderHook(() => useCheckoutPolling(options(load)), { wrapper });
    expect(load).not.toHaveBeenCalled();
  });

  it("times out a loader that ignores abort", async () => {
    let request: AbortSignal | undefined;
    const load: CheckoutPollingOptions["load"] = (_intent, signal) => {
      request = signal;
      return new Promise(() => {});
    };
    const { wrapper } = setup();
    const hook = renderHook(() => useCheckoutPolling({ ...options(load), maxPollMs: 20 }), {
      wrapper,
    });
    await waitFor(() => expect(hook.result.current).toBe("timed_out"));
    expect(request?.aborted).toBe(true);
  });

  it("isolates identities and aborts the old request when signing out", async () => {
    let request: AbortSignal | undefined;
    const load = vi
      .fn<CheckoutPollingOptions["load"]>()
      .mockResolvedValueOnce({ status: "succeeded" })
      .mockImplementation((_intent, signal) => {
        request = signal;
        return new Promise(() => {});
      });
    let input = options(load);
    const { wrapper } = setup();
    const hook = renderHook(() => useCheckoutPolling(input), { wrapper });
    await waitFor(() => expect(hook.result.current).toBe("succeeded"));
    input = { ...input, subject: "bob" };
    hook.rerender();
    expect(hook.result.current).toBe("pending");
    await waitFor(() => expect(request).toBeDefined());
    input = { ...input, subject: null };
    hook.rerender();
    expect(hook.result.current).toBeNull();
    expect(request?.aborted).toBe(true);
  });

  it("pauses a request while unfocused and resumes with the original deadline", async () => {
    let request: AbortSignal | undefined;
    const load = vi
      .fn<CheckoutPollingOptions["load"]>()
      .mockImplementationOnce((_intent, signal) => {
        request = signal;
        return new Promise(() => {});
      })
      .mockResolvedValue({ status: "succeeded" });
    const { wrapper } = setup();
    const hook = renderHook(() => useCheckoutPolling(options(load)), { wrapper });
    await waitFor(() => expect(request).toBeDefined());
    act(() => focusManager.setFocused(false));
    await waitFor(() => expect(request?.aborted).toBe(true));
    expect(load).toHaveBeenCalledTimes(1);
    act(() => focusManager.setFocused(true));
    await waitFor(() => expect(hook.result.current).toBe("succeeded"));
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("enforces bounded timing options", () => {
    const { wrapper } = setup();
    for (const value of [0, -1, Infinity, NaN, 2_147_483_648]) {
      expect(() =>
        renderHook(
          () =>
            useCheckoutPolling({
              ...options(async () => ({ status: "pending" })),
              maxPollMs: value,
            }),
          { wrapper },
        ),
      ).toThrow(RangeError);
    }
  });

  it("preserves the deadline while hidden and releases a canceled request timer", async () => {
    let now = 1_000_000;
    vi.spyOn(Date, "now").mockImplementation(() => now);
    const set = vi.spyOn(globalThis, "setTimeout");
    const clear = vi.spyOn(globalThis, "clearTimeout");
    const load = vi.fn<CheckoutPollingOptions["load"]>(() => new Promise(() => {}));
    const { wrapper } = setup();
    const hook = renderHook(() => useCheckoutPolling({ ...options(load), maxPollMs: 100 }), {
      wrapper,
    });
    await waitFor(() => expect(load).toHaveBeenCalledOnce());
    const timerIndex = set.mock.calls.findIndex((args) => args[1] === 100);
    expect(timerIndex).toBeGreaterThanOrEqual(0);
    const deadlineTimer = set.mock.results[timerIndex]?.value;
    await act(async () => {
      focusManager.setFocused(false);
      await Promise.resolve();
    });
    expect(clear).toHaveBeenCalledWith(deadlineTimer);
    now += 101;
    act(() => focusManager.setFocused(true));
    await waitFor(() => expect(hook.result.current).toBe("timed_out"));
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("does not abort another observer's shared request on unmount", async () => {
    let request: AbortSignal | undefined;
    const load = vi.fn<CheckoutPollingOptions["load"]>((_intent, signal) => {
      request = signal;
      return new Promise(() => {});
    });
    const { wrapper } = setup();
    const first = renderHook(() => useCheckoutPolling(options(load)), { wrapper });
    const second = renderHook(() => useCheckoutPolling(options(load)), { wrapper });
    await waitFor(() => expect(request).toBeDefined());
    expect(load).toHaveBeenCalledOnce();
    first.unmount();
    expect(request?.aborted).toBe(false);
    second.unmount();
    expect(request?.aborted).toBe(true);
  });
});
