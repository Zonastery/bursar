import type DodoPayments from "dodopayments";
import type { SubscriptionOffer } from "../../config/types.js";

type DodoProduct = Awaited<ReturnType<DodoPayments["products"]["retrieve"]>>;

/** Compare a Dodo subscription product with the resolved Bursar offer.
 *
 * Explicit Bursar trials override the product trial duration in checkout;
 * without an override the product must not introduce an unconfigured trial.
 */
export function dodoSubscriptionPriceMatches(
  price: DodoProduct["price"],
  offer: SubscriptionOffer,
): boolean {
  if (price.type !== "recurring_price") return false;
  return (
    price.price === offer.price.amountMinor &&
    price.currency === offer.price.currency &&
    (price.discount_bps ?? (price.discount ?? 0) * 100) === 0 &&
    price.purchasing_power_parity !== true &&
    (offer.trial != null || (price.trial_period_days ?? 0) === 0) &&
    (price.trial_amount ?? 0) === 0 &&
    (offer.price.taxBehavior === "unspecified" ||
      price.tax_inclusive === (offer.price.taxBehavior === "inclusive")) &&
    price.payment_frequency_count === offer.billingInterval.count &&
    price.payment_frequency_interval.toLowerCase() === offer.billingInterval.unit
  );
}
