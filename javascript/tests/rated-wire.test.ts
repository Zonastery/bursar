import { describe, expect, it } from "vitest";
import { callerMetadata } from "../src/credits/rated-wire.js";

describe("rated metadata aliases", () => {
  it("coalesces equal aliases and rejects conflicting values", () => {
    expect(
      callerMetadata(
        { reference_id: "42", referenceId: "42", trace_id: "0123456789abcdef0123456789abcdef" },
        true,
      ),
    ).toEqual({ referenceId: "42", traceId: "0123456789abcdef0123456789abcdef" });
    expect(() => callerMetadata({ reference_id: "first", referenceId: "second" }, true)).toThrow(
      /Conflicting metadata fields/,
    );
  });
  it.each([
    { traceId: "bad" },
    { spanId: "bad" },
    { providerRequestId: "x".repeat(513) },
    { reference_id: 3 },
  ])("rejects invalid known fields", (metadata) => {
    expect(() => callerMetadata(metadata, true)).toThrow();
  });
});
