import {
  BillingService,
  type BillingServiceOptions as InternalBillingOptions,
} from "./billing/billing-service.js";
import type { BillingStore } from "./billing/billing-store.js";
import {
  CreditsService as CreditsServiceImpl,
  type CreditsServiceOptions,
} from "./credits/service.js";
import type { CreditStore } from "./credits/store.js";
import type { CreditEventEmitter } from "./credits/events.js";
import type { BillingEvent, BillingEventResult } from "./billing/types/index.js";
import type { BillingCapability, BillingEventSink } from "./billing/contracts.js";
import { CommerceService } from "./commerce/service.js";
import { CommerceNotConfiguredError } from "./commerce/errors.js";
import type { CommerceOptions } from "./commerce/types.js";
import { AccountService } from "./accounts.js";
import type { CatalogService } from "./catalog-service.js";
import { CapabilityNotConfiguredError } from "./errors.js";
import { normalizeTenantId } from "./shared/postgres-client.js";
import { z } from "zod";

export { AccountService } from "./accounts.js";
export { CatalogService } from "./catalog-service.js";
export type { BillingCapability, BillingEventSink } from "./billing/contracts.js";
export type { CommerceOptions } from "./commerce/types.js";
export type { AccountCreatedInput, AccountCreatedResult } from "./credits/types/index.js";

/** Catalog administration and hook registration are wired once by Bursar. */
export type CreditsService = Omit<
  CreditsServiceImpl,
  "catalog" | "entitlements" | "addPostDeductionHook"
>;

interface BaseBursarOptions {
  creditStore: CreditStore;
  creditsOptions?: CreditsServiceOptions;
  emitter?: CreditEventEmitter;
}

/** Credits-only construction rejects billing options that would otherwise be ignored. */
export interface CreditsOnlyBursarOptions extends BaseBursarOptions {
  billingStore?: undefined;
  billingOptions?: never;
  commerceOptions?: never;
}

/** Bursar supplies the credit provisioning implementation. */
export type BillingServiceOptions = Omit<InternalBillingOptions, "provisioning">;

/** Billing construction may optionally enable commerce. */
export interface BillingBursarOptions extends BaseBursarOptions {
  billingStore: BillingStore;
  billingOptions?: BillingServiceOptions;
  commerceOptions?: CommerceOptions;
}

/** Options for constructing the single application-facing Bursar service. */
export type BursarOptions = CreditsOnlyBursarOptions | BillingBursarOptions;

/**
 * The application-facing Bursar boundary.
 *
 * Credit and billing services are deliberately created together so consumers
 * cannot accidentally construct unrelated services for the same account
 * lifecycle. Provider and application integrations use this facade rather
 * than constructing lifecycle services independently.
 */
export class Bursar implements BillingEventSink {
  readonly credits: CreditsService;
  readonly entitlements: CreditsServiceImpl["entitlements"];
  readonly billing: BillingCapability | null;
  readonly commerce: CommerceService | null;
  readonly catalog: CatalogService;
  readonly accounts: AccountService;

  constructor(options: BursarOptions) {
    if (!z.object({}).safeParse(options).success) {
      throw new TypeError("Bursar options are required");
    }
    if (!options.creditStore) {
      throw new TypeError("Bursar requires a creditStore");
    }
    if (options.billingStore === null) {
      throw new TypeError("billingStore must be a BillingStore when provided");
    }
    for (const optionName of [
      "creditsOptions",
      "billingOptions",
      "commerceOptions",
      "emitter",
    ] as const) {
      if (options[optionName] === null) {
        throw new TypeError(`${optionName} must not be null`);
      }
    }
    if (
      options.billingStore === undefined &&
      (options.billingOptions !== undefined || options.commerceOptions !== undefined)
    ) {
      throw new TypeError("billingOptions and commerceOptions require billingStore");
    }
    if (options.billingOptions && "provisioning" in options.billingOptions) {
      throw new TypeError("billingOptions.provisioning is owned by Bursar");
    }
    const tenants = [
      options.creditStore.tenantId,
      options.billingStore?.tenantId,
      options.commerceOptions?.tenantId,
      options.creditsOptions?.analytics?.tenantId,
      options.creditsOptions?.usageStore?.tenantId,
    ]
      .filter((tenant) => tenant !== undefined)
      .map(normalizeTenantId);
    if (new Set(tenants).size > 1)
      throw new TypeError("Bursar store and commerce tenant IDs must match");
    const environments = [
      options.creditStore.providerEnvironment,
      options.billingStore?.providerEnvironment,
      options.commerceOptions?.providerEnvironment,
    ].filter((environment) => environment !== undefined);
    if (new Set(environments).size > 1) {
      throw new TypeError("Bursar provider environments must match");
    }
    const providerEnvironment =
      options.commerceOptions?.providerEnvironment ?? options.creditStore.providerEnvironment;
    const credits = new CreditsServiceImpl(options.creditStore, {
      options: options.creditsOptions,
      emitter: options.emitter,
      storefrontScope: providerEnvironment && {
        providerEnvironment,
        providers: options.commerceOptions && Object.keys(options.commerceOptions.providers),
      },
    });
    this.credits = credits;
    this.entitlements = credits.entitlements;
    this.catalog = credits.catalog;
    this.accounts = new AccountService(options.creditStore);

    this.billing = options.billingStore
      ? new BillingService(options.billingStore, {
          ...options.billingOptions,
          provisioning: credits,
        })
      : null;
    this.commerce =
      this.billing && options.commerceOptions
        ? new CommerceService(this.billing, credits, {
            ...options.commerceOptions,
            tenantId: tenants[0],
          })
        : null;
    const commerce = this.commerce;
    if (commerce) {
      credits.addPostDeductionHook(async ({ userId }) => {
        await commerce.autoRecharge.processIfNeeded({
          accountId: userId,
        });
      });
    }
  }

  /** Return billing or raise the SDK's typed configuration error. */
  requireBilling(): BillingCapability {
    if (!this.billing) {
      throw new CapabilityNotConfiguredError("billing");
    }
    return this.billing;
  }

  /** Return commerce or raise the SDK's typed configuration error. */
  requireCommerce(): CommerceService {
    if (!this.commerce) {
      throw new CommerceNotConfiguredError("Bursar commerce capability is not configured");
    }
    return this.commerce;
  }

  /**
   * Ingest a normalized provider event through the facade-owned billing
   * lifecycle. Providers must not depend on BillingService directly.
   */
  async ingestBillingEvent(event: BillingEvent): Promise<BillingEventResult> {
    return this.requireBilling().ingestBillingEvent(event);
  }
}
