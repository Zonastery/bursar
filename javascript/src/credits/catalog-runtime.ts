import { Decimal } from "decimal.js";
import { LRUCache } from "lru-cache";
import { z } from "zod";
import {
  canonicalBursarConfigDict,
  type BursarConfigData,
  type CatalogRollout,
} from "../config.js";
import type { PricingEngine } from "../engine.js";
import { PricingEngine as PricingEngineClass } from "../engine.js";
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
  private invalidated = false;
  private readonly cache: LRUCache<string, PricingEngine>;
  private readonly versionEngines = new LRUCache<number, PricingEngine>({
    max: 100,
  });
  private readonly engineVersions = new WeakMap<PricingEngine, number>();

  constructor(
    private readonly store: CreditStore,
    engine: PricingEngine | null,
    private readonly logger: NormalizedLogger,
    private readonly cacheTtlMs: number,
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
        this.invalidated = false;
        this.versionEngines.clear();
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
    const engine = PricingEngineClass.fromDict(active.config, this.store.providerEnvironment);
    this.engineVersions.set(engine, active.version);
    return engine;
  }

  async refreshIfStale(): Promise<void> {
    if (this.cacheTtlMs === 0 && !this.invalidated) return;
    await this.cache.fetch("catalog");
  }

  invalidate(): void {
    this.generation++;
    this.invalidated = true;
    this.cache.delete("catalog");
  }

  async publishAndActivate(
    config: BursarConfigData,
    label?: string | null,
    rollout?: CatalogRollout | null,
  ): Promise<string> {
    this.logger.info("[CatalogService] publishing and activating catalog", {
      label,
    });
    const canonical = canonicalBursarConfigDict(config, this.store.providerEnvironment);
    const revisionId = await this.store.publishAndActivateCatalog(canonical, label, rollout);
    this.clearEngine();
    await this.loadFromStore();
    return revisionId;
  }

  async publishDraft(config: BursarConfigData, label?: string | null): Promise<string> {
    return this.store.publishCatalogDraft(
      canonicalBursarConfigDict(config, this.store.providerEnvironment),
      label,
    );
  }

  async activateRevision(version: number, rollout?: CatalogRollout | null): Promise<string> {
    const id = await this.store.activateCatalogRevision(version, rollout);
    this.clearEngine();
    await this.loadFromStore();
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
      model: z.string().safeParse(metricsOrAmount.dimensions?.model).data ?? null,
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

  private clearEngine(): void {
    this.generation++;
    this.engine = null;
    this.versionEngines.clear();
    this.cache.delete("catalog");
  }

  private setEngine(engine: PricingEngine): void {
    this.generation++;
    this.engine = engine;
    this.invalidated = false;
    this.versionEngines.clear();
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

  private async engineForCatalogVersion(catalogVersion: number): Promise<PricingEngine> {
    const cached = this.versionEngines.get(catalogVersion);
    if (cached) return cached;

    const config = await this.store.getCatalogRevision(catalogVersion);
    if (!config?.config) {
      throw new CatalogNotLoadedError(
        `Catalog revision ${catalogVersion} is unavailable for the pinned plan`,
      );
    }

    const engine = PricingEngineClass.fromDict(config.config, this.store.providerEnvironment);
    this.versionEngines.set(catalogVersion, engine);
    return engine;
  }

  private requireEngine(): PricingEngine {
    if (!this.engine) {
      throw new CatalogNotLoadedError(
        "Catalog is not loaded; call catalog.load() or catalog.publishAndActivate() first",
      );
    }
    return this.engine;
  }
}
