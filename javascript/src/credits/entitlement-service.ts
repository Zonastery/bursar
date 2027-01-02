import { Decimal } from "decimal.js";
import { ConfigError } from "../errors.js";
import type { Entitlement, EntitlementOptions, EntitlementSnapshot } from "../entitlements.js";
import type { CatalogRuntime } from "./catalog-runtime.js";
import type { CreditLeaseWorkflow } from "./lease-workflow.js";
import type { CreditStore } from "./store.js";
import {
  capacityEntitlement,
  meteredEntitlementReasonAt,
  previewMeteredEntitlements,
  type MeteredEntitlementDescriptor,
} from "./metered-entitlements.js";

/** Advisory reads only. Reserving or charging an operation still enforces policy. */
export class EntitlementService {
  constructor(
    private readonly store: Pick<CreditStore, "getUserPlan" | "getQuotaState">,
    private readonly runtime: CatalogRuntime,
    private readonly leases: Pick<CreditLeaseWorkflow, "previewForPlan">,
  ) {}

  private async evaluate(userId: string, options: EntitlementOptions, only?: string) {
    return this.runtime.withFreshQuote(async () => {
      const plan = await this.store.getUserPlan(userId);
      if (!plan.planKey) throw new ConfigError("Effective billing plan is unavailable");
      const engine = await this.runtime.engineForPlan(plan);
      const exposureSource =
        options.exposureCatalog === "active" ? await this.runtime.engineForPlan(null) : engine;
      const selected = engine.entitlementDescriptors(plan.planKey, only, exposureSource);
      if (only !== undefined && !selected.length)
        throw new ConfigError(`Unknown public entitlement '${only}'`);
      const unsupported = selected.filter((item) => !item.supported);
      const items = selected.filter((item) => item.supported);
      const operations: Record<string, MeteredEntitlementDescriptor> = {};
      const features: Record<string, Entitlement> = {};
      for (const { name, kind, source, metrics } of items) {
        if (kind === "operation") {
          operations[name] = { operation: source, metrics };
        } else if (kind === "boolean") {
          const allowed = plan.entitlements[source]?.value === true;
          features[name] = { allowed, reason: allowed ? null : "not_entitled" };
        }
      }
      const [preview] = await Promise.all([
        previewMeteredEntitlements(
          {
            getUserPlan: async () => plan,
            getQuotaState: (id) => this.store.getQuotaState(id),
            canAffordMany: async (id, requests) => {
              const quotes = [];
              // preview_operations accepts at most 100 independent admissions.
              for (let start = 0; start < requests.length; start += 100) {
                quotes.push(
                  ...(await this.leases.previewForPlan(
                    id,
                    requests.slice(start, start + 100),
                    plan,
                  )),
                );
              }
              return quotes;
            },
          },
          userId,
          operations,
        ),
        Promise.all(
          items
            .filter((item) => item.kind === "capacity")
            .map(async ({ name, source }) => {
              const counters = options.counters;
              const count = counters && Object.hasOwn(counters, source) && counters[source];
              if (!count) throw new ConfigError(`Missing capacity counter '${source}'`);
              const current = await count(userId);
              const capacity = capacityEntitlement(plan.entitlements[source]?.value, current);
              features[name] = {
                ...capacity,
                current,
                resetsAt: null,
                reason: capacity.allowed ? null : "capacity_exceeded",
              };
            }),
        ),
      ]);
      for (const item of unsupported) {
        if (item.kind === "operation") {
          preview.features[item.name] = {
            allowed: false,
            reason: "not_entitled",
            limit: null,
            remaining: null,
            resetsAt: null,
            cost: null,
            quotaUnits: new Decimal(1),
          };
        } else if (item.kind === "boolean") {
          features[item.name] = { allowed: false, reason: "not_entitled" };
        } else {
          features[item.name] = {
            allowed: false,
            reason: "capacity_exceeded",
            current: 0,
            limit: 0,
            remaining: 0,
            resetsAt: null,
          };
        }
      }
      for (const [name, access] of Object.entries(preview.features)) {
        features[name] = {
          allowed: access.allowed,
          reason: access.reason,
          resetsAt: access.resetsAt,
          cost: access.cost?.toFixed() ?? null,
          remaining: access.remaining?.toFixed() ?? null,
          limit: access.limit?.toFixed() ?? null,
        };
      }
      return {
        preview,
        snapshot: {
          plan: plan.planKey,
          credits: { available: preview.available.toFixed() },
          features,
        },
      };
    });
  }

  async snapshot(userId: string, options: EntitlementOptions = {}): Promise<EntitlementSnapshot> {
    return (await this.evaluate(userId, options)).snapshot;
  }

  async check(
    userId: string,
    name: string,
    options: EntitlementOptions = {},
  ): Promise<Entitlement> {
    return (await this.evaluate(userId, options, name)).snapshot.features[name]!;
  }

  /** Preview the zero-based nth use without reading unrelated resource counts. */
  async repeatedUse(userId: string, name: string, options: EntitlementOptions = {}) {
    const { preview } = await this.evaluate(userId, options, name);
    const access = preview.features[name];
    if (!access) throw new ConfigError(`Expected an operation for '${name}'`);
    return (offset: number) => meteredEntitlementReasonAt(access, preview.available, offset);
  }
}
