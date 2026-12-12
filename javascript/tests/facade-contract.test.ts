import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { z } from "zod";

import { AccountService, Bursar, CatalogService } from "../src/index.js";
import { BillingService } from "../src/billing/billing-service.js";
import { CommerceService } from "../src/commerce/service.js";
import { CreditsService } from "../src/credits/service.js";
import { BursarRuntime } from "../src/storage/runtime.js";

const contract = z
  .record(z.string(), z.array(z.string()).min(1))
  .parse(
    JSON.parse(readFileSync(new URL("../../common/facade-contract.json", import.meta.url), "utf8")),
  );

const surfaces = {
  bursar: Bursar,
  catalog: CatalogService,
  accounts: AccountService,
  credits: CreditsService,
  billing: BillingService,
  commerce: CommerceService,
  runtime: BursarRuntime,
};

describe("shared facade contract", () => {
  it("covers all services", () => {
    expect(Object.keys(contract).sort()).toEqual(Object.keys(surfaces).sort());
  });

  for (const [surface, target] of Object.entries(surfaces)) {
    it(`exposes every ${surface} operation`, () => {
      for (const name of contract[surface] ?? []) {
        const method = name.replace(/_[a-z]/gu, (word) => word.slice(1).toUpperCase());
        expect(method in target.prototype, `${surface}.${method}`).toBe(true);
      }
    });
  }
});
