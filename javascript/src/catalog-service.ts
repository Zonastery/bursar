import { loadConfigFromDict } from "./config.js";
import type { BursarConfigData, PlanRolloutStrategy, ParsedBursarConfig } from "./config/types.js";
import { CatalogNotLoadedError } from "./errors.js";
import { projectPublicCatalog, type PublicCatalog, type PublicCatalogScope } from "./catalog.js";
import type { CatalogRuntime } from "./credits/catalog-runtime.js";

/** Catalog operations. Configuration writes live here, never in BillingService. */
export class CatalogService {
  constructor(
    private readonly runtime: CatalogRuntime,
    private readonly storefrontScope?: PublicCatalogScope,
  ) {}

  /** Return the active persisted catalog revision, if one exists. */
  getActive() {
    return this.runtime.store.getActiveCatalog();
  }

  /** List revision summaries without fetching the configuration documents. */
  getHistory() {
    return this.runtime.store.getCatalogHistory();
  }

  /** Return the persisted revision, even if it is no longer active. */
  getRevision(version: number) {
    return this.runtime.store.getCatalogRevision(version);
  }

  /** Whether this process currently has a pricing engine loaded. */
  get isLoaded(): boolean {
    return this.runtime.currentEngine !== null;
  }

  /** Load the active persisted catalog into this process. */
  load(): Promise<void> {
    return this.runtime.loadFromStore();
  }

  /** Block until a stale in-process catalog has been refreshed. */
  refresh(): Promise<void> {
    return this.runtime.refreshIfStale();
  }

  /** Force the next refresh to reload the active catalog. */
  invalidate(): void {
    this.runtime.invalidate();
  }

  async getConfig(): Promise<ParsedBursarConfig> {
    const active = await this.getActive();
    if (!active) throw new CatalogNotLoadedError("No active Bursar catalog is available");
    return loadConfigFromDict(active.config, this.runtime.store.providerEnvironment);
  }

  async publicView(options: { region?: string; at?: Date } = {}): Promise<PublicCatalog> {
    return projectPublicCatalog(await this.getConfig(), this.storefrontScope, options);
  }

  publishDraft(config: BursarConfigData, label?: string | null): Promise<string> {
    return this.runtime.publishDraft(config, label);
  }

  previewCatalogRollout(
    config: BursarConfigData,
    rollout?: Record<string, PlanRolloutStrategy> | null,
  ) {
    return this.runtime.store.previewCatalogRollout(config, rollout);
  }

  /** Return the committed revision ID. Load fresh pricing on the next active quote. */
  activate(version: number, rollout?: Record<string, PlanRolloutStrategy> | null): Promise<string> {
    return this.runtime.activateRevision(version, rollout);
  }

  /** Publish and activate atomically. A later refresh loads the new pricing engine. */
  publishAndActivate(
    config: BursarConfigData,
    label?: string | null,
    rollout?: Record<string, PlanRolloutStrategy> | null,
  ): Promise<string> {
    return this.runtime.publishAndActivate(config, label, rollout);
  }

  /** Pin or unpin one current assignment from automatic catalog rollout. */
  setRevisionPin(userId: string, pinned: boolean): Promise<boolean> {
    return this.runtime.store.setPlanRevisionPin(userId, pinned);
  }
}
