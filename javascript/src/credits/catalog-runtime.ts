import { Decimal } from "decimal.js";
import { LRUCache } from "lru-cache";
import {
  canonicalBursarConfigDict,
  type BursarConfigData,
  type PlanRolloutStrategy,
} from "../config.js";
import { PricingEngine } from "../engine.js";
import { LeaseNotFoundError, CatalogNotLoadedError, StaleQuoteError } from "../errors.js";
import type { NormalizedLogger } from "../shared/logger.js";
import type { CreditStore } from "./store.js";
import type { GetUserPlanResult } from "./types/index.js";
import type { ExactAmount, MetricsOrAmount } from "./service-types.js";
import { isAmount, rejectNativeCreditAmount, toDecimal } from "./amount.js";

function toNonNegativeAmount(value: ExactAmount): Decimal {
  const amount = toDecimal(value);
  if (!amount.isFinite() || amount.lt(0)) {
    throw new RangeError("amount must be finite and non-negative");
  }
  return amount;
}

/** Owns catalog publication, cache refresh, and revision-aware pricing engines. */
export class CatalogRuntime {
  private engine: PricingEngine | null;
  private generation = 0;
  private readonly cache: LRUCache<string, PricingEngine>;
  private readonly versionEngines = new LRUCache<number, PricingEngine>({
    max: 100,
    fetchMethod: async (version) => {
      const revision = await this.store.getCatalogRevision(version);
      if (!revision?.config) {
        throw new CatalogNotLoadedError(
          `Catalog revision ${version} is unavailable for the pinned plan`,
        );
      }
      return PricingEngine.fromDict(revision.config, this.store.providerEnvironment);
    },
  });
  private readonly engineVersions = new WeakMap<PricingEngine, number>();

  constructor(
    readonly store: CreditStore,
    engine: PricingEngine | null,
    private readonly logger: NormalizedLogger,
    cacheTtlMs: number,
  ) {
    this.engine = engine;
    this.cache = new LRUCache<string, PricingEngine>({
      max: 1,
      ttl: cacheTtlMs,
      // Consumers must never proceed against a known-stale catalog. The cache
      // still deduplicates concurrent refreshes, but every caller awaits the
      // same fresh value just like the Python SDK's refresh lock.
      allowStale: false,
      fetchMethod: async () => {
        const generation = ++this.generation;
        const engine = await this.fetchEngineFromStore();
        this.assertCurrentGeneration(generation);
        // `lru-cache` installs the returned value when the fetch completes.
        // Calling cache.set() from inside fetchMethod aborts the in-flight
        // refresh with a "replaced" error.
        this.engine = engine;
        return engine;
      },
    });
    if (engine) this.cache.set("catalog", engine);
  }

  get currentEngine(): PricingEngine | null {
    return this.engine;
  }

  async loadFromStore(): Promise<void> {
    const generation = ++this.generation;
    const engine = await this.fetchEngineFromStore();
    this.assertCurrentGeneration(generation);
    this.setEngine(engine);
  }

  private assertCurrentGeneration(generation: number): void {
    if (generation !== this.generation) {
      throw new CatalogNotLoadedError("Catalog changed while loading; reload it again");
    }
  }

  private async fetchEngineFromStore(): Promise<PricingEngine> {
    this.logger.info("[CatalogService] loading active catalog");
    const active = await this.store.getActiveCatalog();
    if (!active) {
      this.logger.warn("[CatalogService] no active catalog revision in store");
      throw new CatalogNotLoadedError("No active catalog revision is available");
    }
    const engine = PricingEngine.fromDict(active.config, this.store.providerEnvironment);
    this.engineVersions.set(engine, active.version);
    return engine;
  }

  async refreshIfStale(): Promise<void> {
    // TTL zero disables expiration. A cold or explicitly emptied cache must still load.
    await this.cache.fetch("catalog");
  }

  invalidate(): void {
    this.generation++;
    this.engine = null;
    this.cache.delete("catalog");
  }

  async publishAndActivate(
    config: BursarConfigData,
    label?: string | null,
    rollout?: Record<string, PlanRolloutStrategy> | null,
  ): Promise<string> {
    this.logger.info("[CatalogService] publishing and activating catalog", {
      label,
    });
    const canonical = canonicalBursarConfigDict(config, this.store.providerEnvironment);
    const revisionId = await this.store.publishAndActivateCatalog(canonical, label, rollout);
    this.invalidate();
    return revisionId;
  }

  async publishDraft(config: BursarConfigData, label?: string | null): Promise<string> {
    return this.store.publishCatalogDraft(
      canonicalBursarConfigDict(config, this.store.providerEnvironment),
      label,
    );
  }

  async activateRevision(
    version: number,
    rollout?: Record<string, PlanRolloutStrategy> | null,
  ): Promise<string> {
    const id = await this.store.activateCatalogRevision(version, rollout);
    this.invalidate();
    return id;
  }

  async costOf(
    metricsOrAmount: MetricsOrAmount,
    userId?: string | null,
    leaseId?: string | null,
    planSnapshot?: GetUserPlanResult,
  ): Promise<{
    amount: Decimal;
    model: string | null;
    catalogVersion: number | null;
    measures?: Record<string, string>;
  }> {
    rejectNativeCreditAmount(metricsOrAmount);
    if (isAmount(metricsOrAmount)) {
      return {
        amount: toNonNegativeAmount(metricsOrAmount),
        model: null,
        catalogVersion: null,
      };
    }
    let engine: PricingEngine;
    let rateCard: string | undefined;
    let catalogVersion: number | null = null;
    if (leaseId != null) {
      if (userId == null) throw new TypeError("userId is required when pricing a lease");
      const context = await this.store.getLeasePricingContext(userId, leaseId);
      if (!context) throw new LeaseNotFoundError(`Lease not found. User=${userId}`);
      if (metricsOrAmount.operation !== context.operationType) {
        throw new TypeError("usage metrics operation must match the reserved operation");
      }
      engine = await this.engineForCatalogVersion(context.catalogVersion);
      catalogVersion = context.catalogVersion;
      rateCard = context.rateCard ?? engine.getRateCardForPlan(context.planKey);
    } else {
      const plan = userId == null ? null : (planSnapshot ?? (await this.store.getUserPlan(userId)));
      engine = await this.engineForPlan(plan);
      catalogVersion = plan?.catalogVersion ?? this.pricingVersion(engine);
      rateCard = plan?.rateCard ?? undefined;
    }
    const breakdown = engine.calculate(metricsOrAmount, {
      rateCard,
    });
    return {
      amount: breakdown.total,
      catalogVersion,
      // SAFETY: PricingEngine.calculate always emits string-valued completed measures.
      measures: breakdown.breakdown.measures as Record<string, string>,
      model:
        typeof metricsOrAmount.dimensions?.model === "string"
          ? metricsOrAmount.dimensions.model
          : null,
    };
  }

  expectedPricing(plan: GetUserPlanResult, version: number | null) {
    return version == null ? null : { planId: plan.planId, catalogVersion: version };
  }

  async withFreshQuote<T>(action: () => Promise<T>): Promise<T> {
    try {
      return await action();
    } catch (error) {
      if (!(error instanceof StaleQuoteError)) throw error;
      await this.loadFromStore();
      return action();
    }
  }

  pricingVersion(engine: PricingEngine): number | null {
    return this.engineVersions.get(engine) ?? null;
  }

  private setEngine(engine: PricingEngine): void {
    this.generation++;
    this.engine = engine;
    this.cache.set("catalog", engine);
  }

  async engineForPlan(plan: GetUserPlanResult | null): Promise<PricingEngine> {
    const catalogVersion = plan?.catalogVersion ?? null;
    if (catalogVersion == null) {
      await this.refreshIfStale();
      return this.requireEngine();
    }

    return this.engineForCatalogVersion(catalogVersion);
  }

  private async engineForCatalogVersion(version: number): Promise<PricingEngine> {
    // Revisions are immutable. Share the active engine and coalesce cold reads per version.
    if (this.engine && this.pricingVersion(this.engine) === version) return this.engine;
    return this.versionEngines.forceFetch(version);
  }

  private requireEngine(): PricingEngine {
    if (!this.engine) {
      throw new CatalogNotLoadedError(
        "Catalog changed while loading. Retry pricing against the active revision.",
      );
    }
    return this.engine;
  }
}
