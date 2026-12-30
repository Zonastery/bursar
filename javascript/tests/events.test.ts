import { describe, it, expect, vi } from "vitest";
import { CreditEventEmitter } from "../src/credits/events.js";
import type { CreditEvent, CreditEventType } from "../src/credits/events.js";

function makeEvent(type: CreditEventType = "credits.deducted"): CreditEvent {
  return { type, timestamp: new Date(), userId: "u1" };
}

describe("CreditEventEmitter", () => {
  it("allows a listener to remove itself without skipping other listeners", () => {
    const emitter = new CreditEventEmitter();
    const other = vi.fn();
    const removeSelf = vi.fn(() => emitter.off("credits.deducted", removeSelf));

    emitter.off("credits.deducted", other);
    emitter.on("credits.deducted", removeSelf);
    emitter.on("credits.deducted", other);

    emitter.emit(makeEvent());
    expect(removeSelf).toHaveBeenCalledOnce();
    expect(other).toHaveBeenCalledOnce();

    emitter.emit(makeEvent());
    expect(removeSelf).toHaveBeenCalledOnce();
    expect(other).toHaveBeenCalledTimes(2);
  });

  it("clears every listener of one type and keeps other subscriptions active", () => {
    const emitter = new CreditEventEmitter();
    const first = vi.fn();
    const second = vi.fn();
    const renewed = vi.fn();
    const cycle = makeEvent("credits.cycle_renewed");
    emitter.on("credits.deducted", first);
    emitter.on("credits.deducted", second);
    emitter.on(cycle.type, renewed);

    emitter.clearType("credits.low_balance");
    emitter.clearType("credits.deducted");
    emitter.emit(makeEvent());
    emitter.emit(cycle);

    expect(first).not.toHaveBeenCalled();
    expect(second).not.toHaveBeenCalled();
    expect(renewed).toHaveBeenCalledExactlyOnceWith(cycle);
  });

  it("clears subscriptions across all event types", () => {
    const emitter = new CreditEventEmitter();
    const listener = vi.fn();
    emitter.on("credits.deducted", listener);
    emitter.on("credits.added", listener);

    emitter.clearAll();
    emitter.emit(makeEvent());
    emitter.emit(makeEvent("credits.added"));
    expect(listener).not.toHaveBeenCalled();
  });

  describe("handler exception isolation", () => {
    it("logs a synchronous handler failure through the injected normalized logger", () => {
      const error = new Error("handler 1 explosion");
      const logError = vi.fn();
      const emitter = new CreditEventEmitter({ error: logError });
      const secondCalls: number[] = [];

      emitter.on("credits.deducted", () => {
        throw error;
      });
      emitter.on("credits.deducted", () => {
        secondCalls.push(1);
      });

      // emit must not propagate the thrown error.
      expect(() => emitter.emit(makeEvent("credits.deducted"))).not.toThrow();

      // Second handler still ran.
      expect(secondCalls).toHaveLength(1);
      expect(logError).toHaveBeenCalledOnce();
      expect(logError).toHaveBeenCalledWith("[CreditEventEmitter] handler failed", {
        eventType: "credits.deducted",
        error,
      });
    });

    it("logs an async handler rejection through the injected normalized logger", async () => {
      const error = new Error("async rejection");
      const logError = vi.fn();
      const emitter = new CreditEventEmitter({ error: logError });

      emitter.on("credits.added", async () => {
        await Promise.resolve();
        throw error;
      });

      expect(() => emitter.emit(makeEvent("credits.added"))).not.toThrow();
      await vi.waitFor(() => expect(logError).toHaveBeenCalledOnce());
      expect(logError).toHaveBeenCalledWith("[CreditEventEmitter] async handler failed", {
        eventType: "credits.added",
        error,
      });
    });

    it("thenable handler rejections are isolated like native promises", async () => {
      const logError = vi.fn();
      const emitter = new CreditEventEmitter({ error: logError });
      const rejection: PromiseLike<void> = {
        then: (onFulfilled, onRejected) =>
          Promise.reject(new Error("thenable rejection")).then(onFulfilled, onRejected),
      };
      emitter.on("credits.added", () => rejection);

      expect(() => emitter.emit(makeEvent("credits.added"))).not.toThrow();
      await vi.waitFor(() => expect(logError).toHaveBeenCalledOnce());
    });

    it("keeps no-argument construction backward compatible", async () => {
      const emitter = new CreditEventEmitter();
      const consoleSpy = vi.spyOn(console, "error").mockImplementation(() => {});
      emitter.on("credits.added", () => {
        throw new Error("sync rejection");
      });
      emitter.on("credits.added", async () => {
        throw new Error("async rejection");
      });

      expect(() => emitter.emit(makeEvent("credits.added"))).not.toThrow();
      await Promise.resolve();
      await Promise.resolve();
      expect(consoleSpy).not.toHaveBeenCalled();
      consoleSpy.mockRestore();
    });

    it("preserves handler isolation when the injected logger throws", async () => {
      const emitter = new CreditEventEmitter({
        error: () => {
          throw new Error("logger unavailable");
        },
      });
      emitter.on("credits.added", () => {
        throw new Error("sync rejection");
      });
      emitter.on("credits.added", async () => {
        throw new Error("async rejection");
      });

      expect(() => emitter.emit(makeEvent("credits.added"))).not.toThrow();
      await Promise.resolve();
      await Promise.resolve();
    });

    it("observes and isolates a rejecting async injected logger", async () => {
      const loggerRejection = Promise.reject(new Error("async logger unavailable"));
      const catchSpy = vi.spyOn(loggerRejection, "catch");
      const emitter = new CreditEventEmitter({ error: () => loggerRejection });
      emitter.on("credits.added", () => {
        throw new Error("listener rejection");
      });

      expect(() => emitter.emit(makeEvent("credits.added"))).not.toThrow();
      expect(catchSpy).toHaveBeenCalledOnce();
      await expect(loggerRejection.catch(() => undefined)).resolves.toBeUndefined();
    });
  });
});
