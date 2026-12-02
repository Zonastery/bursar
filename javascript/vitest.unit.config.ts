import { defineConfig } from "vitest/config";
import base from "./vitest.config.ts";

// Explicitly exclude suites requiring the disposable integration database.
export default defineConfig({
  ...base,
  test: {
    ...base.test,
    globalSetup: [],
    exclude: [
      "**/node_modules/**",
      "tests/auto-recharge-catalog-integration.test.ts",
      "tests/billing-integration.test.ts",
      "tests/commerce-integration.test.ts",
      "tests/credits-resilience-integration.test.ts",
      "tests/postgres-runtime-integration.test.ts",
      "tests/pricing-integration.test.ts",
      "tests/public-catalog-integration.test.ts",
      "tests/security-rls.test.ts",
      "tests/storage-integration.test.ts",
      "tests/store-integration.test.ts",
    ],
  },
});
