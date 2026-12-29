import { AdkEventAccumulator } from "@assistant-ui/react-google-adk";
import { describe, expect, it } from "vitest";
import { getBursarCost } from "../src/assistant-ui.js";

const options = { unitsPerMajor: "1000" };
const call = {
  version: 1,
  chargeId: "a",
  invocationId: "first",
  model: "tutor",
  inputTokens: 100,
  outputTokens: 15,
  credits: "1250",
};

describe("assistant-ui cost meter", () => {
  it("deduplicates replayed ADK deltas and groups only the latest run by model", () => {
    const events = new AdkEventAccumulator();
    const deltas = [
      { "bursar:cost:a": call },
      { "bursar:cost:a": call },
      { "bursar:cost:b": { ...call, invocationId: "second", chargeId: "b", credits: "250" } },
      { "bursar:cost:c": { ...call, invocationId: "second", chargeId: "c", credits: "500" } },
      {
        "bursar:cost:d": {
          ...call,
          invocationId: "second",
          chargeId: "d",
          model: "review",
          credits: "250",
        },
      },
    ];
    for (const [i, stateDelta] of deltas.entries()) {
      events.processEvent({ id: String(i), actions: { stateDelta } });
    }
    expect(getBursarCost(events.getStateDelta(), options)).toEqual({
      runCost: "$1.000",
      sessionCost: "$2.250",
      lines: [
        { model: "tutor", inputTokens: 200, outputTokens: 30, cost: "$0.750", share: 0.75 },
        { model: "review", inputTokens: 100, outputTokens: 15, cost: "$0.250", share: 0.25 },
      ],
    });
  });

  it("keeps a late settlement in the session without changing the reported run", () => {
    const state = {
      "bursar:cost:b": { ...call, invocationId: "second", chargeId: "b", credits: "250" },
      "bursar:latest": "second",
      "bursar:cost:a": call,
    };
    expect(getBursarCost(state, { ...options, currency: "EUR" })).toMatchObject({
      runCost: "€0.250",
      sessionCost: "€1.500",
    });
    expect(getBursarCost({ ...state, "bursar:latest": "unsettled" }, options)).toBeNull();
  });

  it.each([
    ["0", "$0.000", 0],
    ["0.000001", "<$0.000001", 1],
    ["0.001", "$0.000001", 1],
    ["1.2345", "$0.001235", 1],
    ["999.9995", "$1.000", 1],
    ["99999999999999.999999", "$100,000,000,000.000", 1],
    ["99999999999999.998999", "$99,999,999,999.999999", 1],
  ] as const)("formats %s credits without losing precision", (credits, cost, share) => {
    const state = { "bursar:cost:a": { ...call, credits } };
    expect(getBursarCost(state, options)).toMatchObject({
      sessionCost: cost,
      runCost: cost,
      lines: [{ share, cost }],
    });
  });

  it("ignores unrelated state and malformed or mismatched receipts", () => {
    expect(getBursarCost({}, options)).toBeNull();
    expect(getBursarCost({ other: call, "bursar:cost:alias": call }, options)).toBeNull();
    for (const invalid of [
      { version: 2 },
      { credits: "NaN" },
      { credits: "-5" },
      { credits: "Infinity" },
      { credits: "0.1234567" },
      { credits: "01" },
      { credits: 1250 },
      { extra: "private metadata" },
      { inputTokens: 1.5 },
      { outputTokens: -1 },
      { invocationId: "" },
      { model: " " },
    ]) {
      expect(getBursarCost({ "bursar:cost:a": { ...call, ...invalid } }, options)).toBeNull();
    }
  });

  it("rejects unusable display options and unsafe aggregate token counts", () => {
    const state = { "bursar:cost:a": call };
    expect(getBursarCost(state, { unitsPerMajor: "0" })).toBeNull();
    expect(getBursarCost(state, { unitsPerMajor: "-1" })).toBeNull();
    expect(getBursarCost(state, { ...options, currency: "bad currency" })).toBeNull();
    const overflow = { ...call, chargeId: "b", inputTokens: Number.MAX_SAFE_INTEGER };
    expect(getBursarCost({ ...state, "bursar:cost:b": overflow }, options)).toBeNull();
  });
});
