import type { Decimal } from "decimal.js";
import {
  AutoRechargeDisabledError,
  AutoRechargeNotConfiguredError,
  AutoRechargeTermsOutOfRangeError,
  PaymentMethodRequiredError,
  ProviderCapabilityNotSupportedError,
  StoreError,
} from "../errors.js";
import type {
  PaymentMethodInfo,
  PaymentProvider,
  SavedPaymentChargeResult,
} from "../providers/types.js";
import { SavedPaymentChargeRejectedError } from "../providers/types.js";
import { persistedDiagnosticSummary } from "../shared/diagnostics.js";
import type { BillingStore } from "./billing-store.js";
import type { AutoRechargeDecision, BillingAutoRechargeStatus } from "./types/index.js";

export type AutoRechargeOutcome =
  | AutoRechargeDecision
  | "payment_method_required"
  | "submitted"
  | "action_required"
  | "failed";
export interface AutoRechargeProcessResult {
  outcome: AutoRechargeOutcome;
  charge?: SavedPaymentChargeResult | null;
}
export type AutoRechargeStore = Pick<
  BillingStore,
  | "autoRechargeDecision"
  | "getAutoRechargeStatus"
  | "enableAutoRecharge"
  | "disableAutoRecharge"
  | "resumeAutoRecharge"
  | "pauseAutoRecharge"
  | "claimAutoRechargeAttempt"
  | "updateAutoRechargeAttempt"
  | "getBillingCustomerByUserId"
>;

export class AutoRechargeService {
  constructor(private readonly store: AutoRechargeStore) {}

  private async paymentMethod(
    userId: string,
    provider: PaymentProvider,
  ): Promise<{ customerId: string; method: PaymentMethodInfo } | null> {
    const customer = await this.store.getBillingCustomerByUserId(userId, provider.provider);
    if (!customer) return null;
    if (!provider.listPaymentMethods)
      throw new ProviderCapabilityNotSupportedError(provider.provider, "listPaymentMethods");
    const methods = await provider.listPaymentMethods(customer.providerCustomerId);
    const method =
      methods.find((candidate) => candidate.isDefault) ??
      (methods.length === 1 ? methods[0] : null);
    return method ? { customerId: customer.providerCustomerId, method } : null;
  }

  getStatus(input: {
    userId: string;
    provider: PaymentProvider;
  }): Promise<BillingAutoRechargeStatus | null> {
    return this.store.getAutoRechargeStatus(input.userId, input.provider.provider);
  }

  async enable(input: {
    userId: string;
    provider: PaymentProvider;
    topupKey?: string | null;
    quantity?: number | null;
    threshold?: Decimal | null;
    returnUrl?: string;
  }): Promise<BillingAutoRechargeStatus | null> {
    if (!input.provider.chargeSavedPaymentMethod)
      throw new ProviderCapabilityNotSupportedError(
        input.provider.provider,
        "chargeSavedPaymentMethod",
      );
    if (!(await this.paymentMethod(input.userId, input.provider)))
      throw new PaymentMethodRequiredError();
    const outcome = await this.store.enableAutoRecharge(
      input.userId,
      input.provider.provider,
      input.topupKey ?? null,
      input.quantity ?? null,
      input.threshold ?? null,
    );
    if (outcome === "not_configured") throw new AutoRechargeNotConfiguredError();
    if (outcome === "out_of_range") throw new AutoRechargeTermsOutOfRangeError();
    if (outcome !== "enabled")
      throw new StoreError("auto-recharge enrollment returned an invalid outcome", {
        indeterminate: true,
      });
    await this.processIfNeeded(input);
    return this.getStatus(input);
  }

  async disable(userId: string): Promise<void> {
    await this.store.disableAutoRecharge(userId);
  }

  async retry(input: {
    userId: string;
    provider: PaymentProvider;
    returnUrl?: string;
  }): Promise<AutoRechargeProcessResult> {
    if ((await this.store.autoRechargeDecision(input.userId)) === "disabled")
      throw new AutoRechargeDisabledError();
    if (!(await this.store.resumeAutoRecharge(input.userId))) return { outcome: "terms_changed" };
    return this.processIfNeeded(input);
  }

  async processIfNeeded(input: {
    userId: string;
    provider: PaymentProvider;
    returnUrl?: string;
  }): Promise<AutoRechargeProcessResult> {
    const decision = await this.store.autoRechargeDecision(input.userId);
    if (decision !== "due") return { outcome: decision };
    if (!input.provider.chargeSavedPaymentMethod)
      throw new ProviderCapabilityNotSupportedError(
        input.provider.provider,
        "chargeSavedPaymentMethod",
      );
    const status = await this.store.getAutoRechargeStatus(input.userId, input.provider.provider);
    if (!status || status.provider !== input.provider.provider) return { outcome: "terms_changed" };
    const payment = await this.paymentMethod(input.userId, input.provider);
    if (!payment) {
      await this.store.pauseAutoRecharge(input.userId, "payment_method_required");
      return { outcome: "payment_method_required" };
    }
    const attempt = await this.store.claimAutoRechargeAttempt(input.userId);
    if (!attempt) return { outcome: await this.store.autoRechargeDecision(input.userId) };
    if (attempt.provider !== input.provider.provider) {
      await this.store.updateAutoRechargeAttempt({
        userId: input.userId,
        id: attempt.id,
        state: "failed",
        failureCode: "provider_changed",
      });
      return { outcome: "failed" };
    }
    let charge: SavedPaymentChargeResult;
    try {
      charge = await input.provider.chargeSavedPaymentMethod({
        customerId: payment.customerId,
        paymentMethodId: payment.method.id,
        productId: attempt.providerProductId,
        quantity: attempt.quantity,
        expectedAmountMinor: attempt.quotedAmountMinor,
        expectedCurrency: attempt.currency,
        expectedTaxBehavior: attempt.taxBehavior,
        returnUrl: input.returnUrl,
        idempotencyKey: `auto-recharge:${attempt.id}`,
        metadata: {
          auto_recharge_attempt_id: attempt.id,
          purpose: "credit_topup",
          bursar_account_id: input.userId,
        },
      });
    } catch (cause) {
      if (cause instanceof SavedPaymentChargeRejectedError) {
        await this.store.updateAutoRechargeAttempt({
          userId: input.userId,
          id: attempt.id,
          state: "failed",
          failureCode: "provider_terms_rejected",
        });
        return { outcome: "failed" };
      }
      await this.store.updateAutoRechargeAttempt({
        userId: input.userId,
        id: attempt.id,
        state: "unknown",
        failureCode: "provider_request_failed",
        failureMessage: persistedDiagnosticSummary(cause, "auto_recharge_provider_failed"),
      });
      throw cause;
    }
    if (charge.status === "requires_customer_action") {
      await this.store.updateAutoRechargeAttempt({
        userId: input.userId,
        id: attempt.id,
        state: "action_required",
        providerAttemptId: charge.providerPaymentId ?? null,
      });
      return { outcome: "action_required", charge };
    }
    if (
      [
        "succeeded",
        "processing",
        "requires_merchant_action",
        "requires_confirmation",
        "requires_capture",
        "partially_captured",
        "partially_captured_and_capturable",
      ].includes(charge.status)
    ) {
      await this.store.updateAutoRechargeAttempt({
        userId: input.userId,
        id: attempt.id,
        state: "processing",
        providerAttemptId: charge.providerPaymentId ?? null,
      });
      return { outcome: "submitted", charge };
    }
    await this.store.updateAutoRechargeAttempt({
      userId: input.userId,
      id: attempt.id,
      state: "failed",
      providerAttemptId: charge.providerPaymentId ?? null,
      failureCode: "payment_failed",
    });
    return { outcome: "failed", charge };
  }
}
