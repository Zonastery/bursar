import {
  projectPublicCatalog,
  publicWindow,
  type PublicCatalogScope,
  type PublicCatalogWindow,
} from "./catalog.js";
import type { ParsedBursarConfig } from "./config.js";
import { PricingEngine } from "./engine.js";
import { pricingDecimal } from "./pricing-decimal.js";

/** Fixed credit costs keyed by plan and public operation alias. Null means denied or variable. */
export function projectPublicOperationCosts(
  config: ParsedBursarConfig,
): Record<string, Record<string, string | null>> {
  const engine = new PricingEngine(config);
  return Object.fromEntries(
    Object.keys(config.plans).map((planKey) => [
      planKey,
      Object.fromEntries(
        engine
          .entitlementDescriptors(planKey)
          .filter((item) => item.kind === "operation")
          .map((item) => [
            item.name,
            item.metrics
              ? engine
                  .calculate(
                    { operation: item.source, ...item.metrics },
                    { rateCard: config.plans[planKey]!.rateCard },
                  )
                  .total.toFixed()
              : null,
          ]),
      ),
    ]),
  );
}

export interface PublicAutoRechargeTerms {
  topupKey: string;
  quantity: number;
  credits: string;
  amountMinor: number;
  currency: string;
  taxBehavior: "inclusive" | "exclusive" | "unspecified";
  thresholdCredits: string;
  maxPurchases: number;
  limitWindow: PublicCatalogWindow;
  cooldown: { unit: string; count: number };
  maxConsecutiveFailures: number;
}

/** Default enrollment terms, if the default offer is available in this storefront. */
export function projectPublicAutoRechargeTerms(
  config: ParsedBursarConfig,
  scope: PublicCatalogScope,
  availability: { region?: string; at?: Date } = {},
): PublicAutoRechargeTerms | null {
  const recharge = config.commerce.autoRecharge;
  const key = recharge?.eligibleTopups[0];
  if (!recharge || !key) return null;
  const offer = projectPublicCatalog(config, scope, availability).topups.find(
    (item) => item.key === key,
  );
  if (!offer || offer.creditsPerUnit === undefined) return null;
  const quantity = recharge.quantity.default;
  const amountMinor = offer.price.amountMinor * quantity;
  if (!Number.isSafeInteger(amountMinor)) return null;
  return {
    topupKey: key,
    quantity,
    credits: pricingDecimal(offer.creditsPerUnit).mul(quantity).toFixed(),
    amountMinor,
    currency: offer.price.currency,
    taxBehavior: offer.price.taxBehavior,
    thresholdCredits: recharge.balanceBelow.default.toFixed(),
    maxPurchases: recharge.limits.maxPurchases,
    limitWindow: publicWindow(recharge.limits.window),
    cooldown: { ...recharge.limits.cooldown },
    maxConsecutiveFailures: recharge.limits.maxConsecutiveFailures,
  };
}
