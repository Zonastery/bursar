import type { BursarConfigData } from "../../src/config.js";

export const baseConfig = () =>
  ({
    version: 1,
    catalog: { default_plan: "pro" },
    pricing: {
      operations: {
        completion: {
          measures: {
            input_tokens: { unit: "token" },
            output_tokens: { unit: "token", required: false },
          },
          dimensions: { model: { type: "string" } },
        },
        image: {
          measures: { images: { unit: "image" } },
          dimensions: {},
        },
      },
      rate_cards: {
        standard: {
          operations: {
            completion: {
              rules: [
                {
                  when: { model: { op: "prefix", value: "gpt-" } },
                  charge: {
                    type: "per_unit",
                    measure: "input_tokens",
                    rate: "2.000000",
                  },
                },
              ],
              unmatched: {
                action: "charge",
                charge: {
                  type: "sum",
                  components: [
                    {
                      type: "per_unit",
                      measure: "input_tokens",
                      rate: "1.000000",
                    },
                    {
                      type: "per_unit",
                      measure: "output_tokens",
                      rate: "1.000000",
                    },
                  ],
                },
              },
            },
          },
        },
      },
    },
    credits: {
      buckets: {
        gifted: {
          priority: 10,
          expiry: {
            type: "after_grant",
            interval: { unit: "day", count: 7 },
            timezone: "UTC",
          },
        },
        purchased: { priority: 20 },
      },
      default_bucket: "purchased",
      policies: {
        prepaid: { type: "prepaid" },
        invoice: { type: "credit_line", limit: "500" },
      },
    },
    entitlements: {
      features: {
        tutor_chat: { type: "boolean", default: false },
        access_level: {
          type: "enum",
          values: ["basic", "full"],
          default: "basic",
        },
      },
    },
    admission: {
      policies: {
        interactive: {
          max_in_flight: 5,
          operations: { completion: { max_in_flight: 2 } },
        },
      },
    },
    plans: {
      pro: {
        display_name: "Pro",
        rank: 1,
        rate_card: "standard",
        allowed_operations: ["completion"],
        features: { tutor_chat: true, access_level: "full" },
        credit_allowance: {
          amount: "10.000000",
          priority: 15,
          window: { type: "calendar", unit: "month", timezone: "UTC" },
        },
        quotas: {
          token_budget: {
            operation: "completion",
            measure: "input_tokens",
            limit: "1000.000000",
            window: {
              type: "rolling",
              duration: { unit: "day", count: 30 },
            },
            enforcement: "block",
            emit_at_percent: [80, 100],
          },
        },
        credit_policy: "invoice",
        admission_policy: "interactive",
      },
    },
  }) satisfies BursarConfigData;
