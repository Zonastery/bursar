package bursar

import (
	"encoding/json"
	"maps"
	"reflect"

	"github.com/shopspring/decimal"
)

// CanonicalBursarConfigDict parses a raw catalog and returns its canonical
// snake_case representation. Decimal values are rendered at Bursar's stable
// six-place accounting precision.
func CanonicalBursarConfigDict(data map[string]any) (map[string]any, error) {
	config, err := LoadConfigFromMap(data)
	if err != nil {
		return nil, err
	}
	return CanonicalParsedBursarConfigDict(config), nil
}

// CanonicalParsedBursarConfigDict serializes a validated parsed catalog
// without reinterpreting it as raw input. The returned map is detached.
func CanonicalParsedBursarConfigDict(config *BursarConfig) map[string]any {
	if config == nil {
		return nil
	}
	result := map[string]any{
		"version": config.Version,
		"credits": canonicalCredits(config.Credits),
	}
	if config.Catalog.DefaultPlan != nil {
		result["catalog"] = map[string]any{"default_plan": *config.Catalog.DefaultPlan}
	} else {
		result["catalog"] = map[string]any{}
	}
	if config.Catalog.SubscriptionEndPlan != nil {
		result["catalog"].(map[string]any)["subscription_end_plan"] = *config.Catalog.SubscriptionEndPlan
	}
	if config.Pricing != nil {
		result["pricing"] = canonicalPricing(*config.Pricing)
	}
	result["entitlements"] = canonicalEntitlements(config.Entitlements)
	result["admission"] = canonicalAdmission(config.Admission)
	result["plans"] = canonicalPlans(config.Plans)
	result["commerce"] = canonicalCommerce(config.Commerce)
	return canonicalJSONMap(result)
}

// canonicalJSONMap converts Go-specific typed slices and maps into the JSON
// value shapes accepted by the shared JSON Schema validator without routing
// financial integers through float64.
func canonicalJSONMap(value map[string]any) map[string]any {
	converted, _ := canonicalJSONValue(value).(map[string]any)
	return converted
}

func canonicalJSONValue(value any) any {
	switch typed := value.(type) {
	case map[string]any:
		result := make(map[string]any, len(typed))
		for key, child := range typed {
			result[key] = canonicalJSONValue(child)
		}
		return result
	case []any:
		result := make([]any, len(typed))
		for index, child := range typed {
			result[index] = canonicalJSONValue(child)
		}
		return result
	case decimal.Decimal, json.Number, string, bool, nil,
		int, int8, int16, int32, int64, uint, uint8, uint16, uint32, uint64,
		float32, float64:
		return value
	}
	raw := reflect.ValueOf(value)
	if !raw.IsValid() {
		return nil
	}
	if raw.Kind() == reflect.Slice || raw.Kind() == reflect.Array {
		result := make([]any, raw.Len())
		for index := 0; index < raw.Len(); index++ {
			result[index] = canonicalJSONValue(raw.Index(index).Interface())
		}
		return result
	}
	if raw.Kind() == reflect.Map && raw.Type().Key().Kind() == reflect.String {
		result := make(map[string]any, raw.Len())
		iterator := raw.MapRange()
		for iterator.Next() {
			result[iterator.Key().String()] = canonicalJSONValue(iterator.Value().Interface())
		}
		return result
	}
	return value
}

func amountConfigString(value Amount) string {
	return value.String()
}

func canonicalDuration(value Duration) map[string]any {
	return map[string]any{"unit": value.Unit, "count": value.Count}
}

func canonicalInterval(value BillingInterval) map[string]any {
	return map[string]any{"unit": value.Unit, "count": value.Count}
}

func canonicalWindow(value Window) map[string]any {
	switch value.Type {
	case "rolling":
		result := map[string]any{"type": "rolling"}
		if value.Duration != nil {
			result["duration"] = canonicalDuration(*value.Duration)
		}
		return result
	case "plan_assignment":
		result := map[string]any{"type": "plan_assignment", "timezone": value.Timezone}
		if value.Interval != nil {
			result["interval"] = canonicalInterval(*value.Interval)
		}
		return result
	default:
		return map[string]any{"type": "calendar", "unit": value.Unit, "count": value.Count, "timezone": value.Timezone}
	}
}

func canonicalExpiry(value ExpiryPolicy) map[string]any {
	result := map[string]any{"type": value.Type}
	switch value.Type {
	case "after_grant":
		if value.Interval != nil {
			result["interval"] = canonicalInterval(*value.Interval)
		}
		result["timezone"] = value.Timezone
	case "end_of_window":
		if value.Window != nil {
			result["window"] = canonicalWindow(*value.Window)
		}
	case "fixed_at":
		if value.At != nil {
			result["at"] = *value.At
		}
	}
	return result
}

func canonicalAvailability(value Availability) map[string]any {
	result := map[string]any{"regions": append([]string(nil), value.Regions...)}
	if value.StartsAt != nil {
		result["starts_at"] = *value.StartsAt
	}
	if value.EndsAt != nil {
		result["ends_at"] = *value.EndsAt
	}
	return result
}

func canonicalCredits(value CreditsConfig) map[string]any {
	buckets := make(map[string]any, len(value.Buckets))
	for key, bucket := range value.Buckets {
		buckets[key] = map[string]any{"priority": bucket.Priority, "expiry": canonicalExpiry(bucket.Expiry)}
	}
	policies := make(map[string]any, len(value.Policies))
	for key, policy := range value.Policies {
		entry := map[string]any{"type": policy.Type}
		if policy.Limit != nil {
			entry["limit"] = amountConfigString(*policy.Limit)
		}
		policies[key] = entry
	}
	programs := make(map[string]any, len(value.GrantPrograms))
	for key, program := range value.GrantPrograms {
		awards := make([]any, 0, len(program.Awards))
		for _, award := range program.Awards {
			entry := map[string]any{"recipient": award.Recipient, "amount": amountConfigString(award.Amount), "bucket": award.Bucket}
			if award.Expiry != nil {
				entry["expiry"] = canonicalExpiry(*award.Expiry)
			}
			awards = append(awards, entry)
		}
		entry := map[string]any{
			"trigger": program.Trigger, "awards": awards,
			"eligibility":            map[string]any{"plans": append([]string(nil), program.EligibilityPlans...), "regions": append([]string(nil), program.EligibilityRegions...)},
			"max_awards_per_subject": program.MaxAwardsPerSubject, "idempotency_scope": program.IdempotencyScope,
		}
		if program.Availability != nil {
			entry["availability"] = canonicalAvailability(*program.Availability)
		}
		programs[key] = entry
	}
	result := map[string]any{"buckets": buckets, "policies": policies, "grant_programs": programs}
	if value.DefaultBucket != nil {
		result["default_bucket"] = *value.DefaultBucket
	}
	if value.Display != nil {
		result["display"] = map[string]any{"currency": value.Display.Currency, "units_per_major": amountConfigString(value.Display.UnitsPerMajor)}
	}
	return result
}

func canonicalEntitlements(value EntitlementsConfig) map[string]any {
	features := make(map[string]any, len(value.Features))
	for key, definition := range value.Features {
		entry := map[string]any{"type": definition.Type, "default": definition.Default}
		if len(definition.Values) > 0 {
			entry["values"] = append([]string(nil), definition.Values...)
		}
		if definition.Minimum != nil {
			entry["minimum"] = *definition.Minimum
		}
		if definition.Maximum != nil {
			entry["maximum"] = *definition.Maximum
		}
		if definition.Pattern != nil {
			entry["pattern"] = *definition.Pattern
		}
		features[key] = entry
	}
	return map[string]any{"features": features}
}

func canonicalAdmission(value AdmissionConfig) map[string]any {
	policies := make(map[string]any, len(value.Policies))
	for key, policy := range value.Policies {
		operations := make(map[string]any, len(policy.Operations))
		for operation, definition := range policy.Operations {
			operations[operation] = map[string]any{"max_in_flight": definition.MaxInFlight}
		}
		entry := map[string]any{"operations": operations}
		if policy.DeferredSettlement != nil {
			mapping := make(map[string]any, len(policy.DeferredSettlement))
			for operation, feature := range policy.DeferredSettlement {
				mapping[operation] = feature
			}
			entry["deferred_settlement"] = mapping
		}
		if policy.MaxInFlight != nil {
			entry["max_in_flight"] = *policy.MaxInFlight
		}
		policies[key] = entry
	}
	return map[string]any{"policies": policies}
}

func canonicalMatcher(value DimensionMatcher) map[string]any {
	result := map[string]any{"op": value.Op}
	switch value.Op {
	case "eq", "prefix":
		result["value"] = canonicalMatcherScalar(value.Value)
	case "in", "not_in":
		items := make([]any, len(value.Values))
		for index, item := range value.Values {
			items[index] = canonicalMatcherScalar(item)
		}
		result["values"] = items
	case "range":
		if value.GT != nil {
			result["gt"] = amountConfigString(*value.GT)
		}
		if value.GTE != nil {
			result["gte"] = amountConfigString(*value.GTE)
		}
		if value.LT != nil {
			result["lt"] = amountConfigString(*value.LT)
		}
		if value.LTE != nil {
			result["lte"] = amountConfigString(*value.LTE)
		}
	}
	return result
}

func canonicalMatcherScalar(value MatcherScalar) any {
	if amount, ok := value.(decimal.Decimal); ok {
		return amountConfigString(amount)
	}
	return value
}

func canonicalCharge(value Charge) map[string]any {
	result := map[string]any{"type": value.Type}
	switch value.Type {
	case "flat":
		result["amount"] = amountConfigString(value.Amount)
	case "per_unit":
		result["measure"] = value.Measure
		result["rate"] = amountConfigString(value.Rate)
		result["unit_size"] = amountConfigString(value.UnitSize)
	case "package":
		result["measure"] = value.Measure
		result["units"] = amountConfigString(value.Units)
		result["amount"] = amountConfigString(value.Amount)
		result["rounding"] = value.Rounding
	case "graduated", "volume":
		result["measure"] = value.Measure
		tiers := make([]any, 0, len(value.Tiers))
		for _, tier := range value.Tiers {
			entry := map[string]any{"rate": amountConfigString(tier.Rate)}
			if tier.UpTo != nil {
				entry["up_to"] = amountConfigString(*tier.UpTo)
			}
			tiers = append(tiers, entry)
		}
		result["tiers"] = tiers
	case "expression":
		result["formula"] = value.Formula
	case "sum":
		components := make([]any, 0, len(value.Components))
		for _, component := range value.Components {
			components = append(components, canonicalCharge(component))
		}
		result["components"] = components
	}
	return result
}

func canonicalPricing(value PricingConfig) map[string]any {
	operations := make(map[string]any, len(value.Operations))
	for key, operation := range value.Operations {
		measures := make(map[string]any, len(operation.Measures))
		for name, definition := range operation.Measures {
			measures[name] = map[string]any{"unit": definition.Unit, "required": definition.Required}
		}
		dimensions := make(map[string]any, len(operation.Dimensions))
		for name, definition := range operation.Dimensions {
			dimensions[name] = map[string]any{"type": definition.Type, "required": definition.Required}
		}
		operations[key] = map[string]any{"measures": measures, "dimensions": dimensions}
	}
	cards := make(map[string]any, len(value.RateCards))
	for key, card := range value.RateCards {
		operationPrices := make(map[string]any, len(card.Operations))
		for operation, price := range card.Operations {
			rules := make([]any, 0, len(price.Rules))
			for _, rule := range price.Rules {
				when := make(map[string]any, len(rule.When))
				for name, matcher := range rule.When {
					when[name] = canonicalMatcher(matcher)
				}
				rules = append(rules, map[string]any{"when": when, "charge": canonicalCharge(rule.Charge)})
			}
			unmatched := map[string]any{"action": price.Unmatched.Action}
			if price.Unmatched.Charge != nil {
				unmatched["charge"] = canonicalCharge(*price.Unmatched.Charge)
			}
			operationPrices[operation] = map[string]any{"rules": rules, "unmatched": unmatched}
		}
		entry := map[string]any{"operations": operationPrices}
		if card.Extends != nil {
			entry["extends"] = *card.Extends
		}
		cards[key] = entry
	}
	return map[string]any{"operations": operations, "rate_cards": cards}
}

func canonicalPlans(value map[string]PlanDefinition) map[string]any {
	plans := make(map[string]any, len(value))
	for key, plan := range value {
		features := maps.Clone(plan.Features)
		quotas := make(map[string]any, len(plan.Quotas))
		for quotaKey, quota := range plan.Quotas {
			quotas[quotaKey] = map[string]any{
				"operation": quota.Operation, "measure": quota.Measure, "limit": amountConfigString(quota.Limit),
				"window": canonicalWindow(quota.Window), "enforcement": quota.Enforcement,
				"emit_at_percent": append([]int(nil), quota.EmitAtPercent...),
			}
		}
		var access any = plan.OperationAccess
		if plan.OperationAccess == "" {
			access = "none"
			if len(plan.AllowedOperations) > 0 {
				access = plan.AllowedOperations
			}
		}
		if plan.OperationAccess == "listed" {
			access = plan.AllowedOperations
		}
		entry := map[string]any{
			"display_name": plan.DisplayName, "rank": plan.Rank, "tier": plan.Tier,
			"allowed_operations": access,
			"features":           features, "quotas": quotas,
			"evolution": map[string]any{"default_rollout": plan.Evolution.DefaultRollout},
		}
		if plan.Description != nil {
			entry["description"] = *plan.Description
		}
		if plan.RateCard != nil {
			entry["rate_card"] = *plan.RateCard
		}
		if plan.CreditAllowance != nil {
			entry["credit_allowance"] = map[string]any{
				"amount": amountConfigString(plan.CreditAllowance.Amount), "priority": plan.CreditAllowance.Priority,
				"window": canonicalWindow(plan.CreditAllowance.Window),
			}
		}
		if plan.CreditPolicy != nil {
			entry["credit_policy"] = *plan.CreditPolicy
		}
		if plan.AdmissionPolicy != nil {
			entry["admission_policy"] = *plan.AdmissionPolicy
		}
		plans[key] = entry
	}
	return plans
}

func canonicalProviderReference(value ProviderReference) map[string]any {
	result := map[string]any{"type": value.Type}
	for field, id := range map[string]ProviderID{"price_id": value.PriceID, "product_id": value.ProductID, "external_id": value.ExternalID} {
		if id.value != nil {
			result[field] = id.canonical()
		}
	}
	if value.ObjectKind != nil {
		result["object_kind"] = *value.ObjectKind
	}
	return result
}

func canonicalCommerce(value CommerceConfig) map[string]any {
	providers := make(map[string]any, len(value.Providers))
	for key, provider := range value.Providers {
		entry := map[string]any{"type": provider.Type}
		if provider.Adapter != nil {
			entry["adapter"] = *provider.Adapter
		}
		providers[key] = entry
	}
	offers := make(map[string]any, len(value.Offers))
	for key, offer := range value.Offers {
		references := make(map[string]any, len(offer.Providers))
		for providerKey, reference := range offer.Providers {
			references[providerKey] = canonicalProviderReference(reference)
		}
		entry := map[string]any{
			"type": offer.Type, "display_name": offer.DisplayName, "sort_order": offer.SortOrder,
			"price":     map[string]any{"amount_minor": offer.Price.AmountMinor, "currency": offer.Price.Currency, "tax_behavior": offer.Price.TaxBehavior},
			"providers": references,
		}
		if offer.Description != nil {
			entry["description"] = *offer.Description
		}
		if offer.Availability != nil {
			entry["availability"] = canonicalAvailability(*offer.Availability)
		}
		if offer.Type == "subscription" {
			if offer.Plan != nil {
				entry["plan"] = *offer.Plan
			}
			if offer.BillingInterval != nil {
				entry["billing_interval"] = canonicalInterval(*offer.BillingInterval)
			}
			if offer.Trial != nil {
				entry["trial"] = canonicalInterval(*offer.Trial)
			}
			if offer.CycleGrant != nil {
				entry["cycle_grant"] = map[string]any{
					"amount": amountConfigString(offer.CycleGrant.Amount), "bucket": offer.CycleGrant.Bucket,
					"renewal": offer.CycleGrant.Renewal, "expiry": canonicalExpiry(offer.CycleGrant.Expiry),
				}
			}
		} else {
			if offer.CreditsPerUnit != nil {
				entry["credits_per_unit"] = amountConfigString(*offer.CreditsPerUnit)
			}
			if offer.Quantity != nil {
				entry["quantity"] = map[string]any{
					"minimum": offer.Quantity.Minimum, "maximum": offer.Quantity.Maximum, "default": offer.Quantity.Default,
				}
			}
			if offer.Bucket != nil {
				entry["bucket"] = *offer.Bucket
			}
			if offer.Expiry != nil {
				entry["expiry"] = canonicalExpiry(*offer.Expiry)
			}
			entry["lot_behavior"] = offer.LotBehavior
		}
		offers[key] = entry
	}
	result := map[string]any{"providers": providers, "offers": offers}
	if len(value.SubscriptionChanges) > 0 {
		changes := make(map[string]any, len(value.SubscriptionChanges))
		for key, policy := range value.SubscriptionChanges {
			changes[key] = map[string]any{
				"effective": policy.Effective, "proration": policy.Proration, "payment_failure": policy.PaymentFailure,
			}
		}
		result["subscription_changes"] = changes
	}
	if value.AutoRecharge != nil {
		auto := value.AutoRecharge
		result["auto_recharge"] = map[string]any{
			"eligible_topups": append([]string(nil), auto.EligibleTopups...),
			"balance_below": map[string]any{
				"minimum": amountConfigString(auto.BalanceBelow.Minimum), "maximum": amountConfigString(auto.BalanceBelow.Maximum),
				"default": amountConfigString(auto.BalanceBelow.Default),
			},
			"rearm_above": amountConfigString(auto.RearmAbove),
			"quantity":    map[string]any{"minimum": auto.Quantity.Minimum, "maximum": auto.Quantity.Maximum, "default": auto.Quantity.Default},
			"limits": map[string]any{
				"max_purchases": auto.Limits.MaxPurchases, "window": canonicalWindow(auto.Limits.Window),
				"max_charge_minor": auto.Limits.MaxChargeMinor, "cooldown": canonicalDuration(auto.Limits.Cooldown),
				"max_consecutive_failures": auto.Limits.MaxConsecutiveFailure, "failure_action": auto.Limits.FailureAction,
			},
		}
	}
	return result
}

// CanonicalCatalogRolloutDict serializes a validated rollout manifest.
func CanonicalCatalogRolloutDict(value map[string]any) (map[string]any, error) {
	rollout, err := LoadCatalogRollout(value)
	if err != nil {
		return nil, err
	}
	plans := make(map[string]any, len(rollout.Plans))
	for key, policy := range rollout.Plans {
		plans[key] = map[string]any{"effective": policy.Effective, "include_pinned": policy.IncludePinned}
	}
	return map[string]any{"plans": plans}, nil
}
