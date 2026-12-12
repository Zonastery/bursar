package bursar

import (
	"fmt"
	"slices"

	"github.com/dlclark/regexp2"
)

func (commerce CommerceConfig) subscriptionPlans() map[string]struct{} {
	subscriptionPlans := map[string]struct{}{}
	for _, offer := range commerce.Offers {
		if offer.Type == "subscription" && offer.Plan != nil {
			subscriptionPlans[*offer.Plan] = struct{}{}
		}
	}
	return subscriptionPlans
}

func parsePlans(
	value any,
	pricing *PricingConfig,
	credits CreditsConfig,
	entitlements EntitlementsConfig,
	admission AdmissionConfig,
	commerce CommerceConfig,
) (map[string]PlanDefinition, error) {
	if value == nil {
		return map[string]PlanDefinition{}, nil
	}
	raw, err := configObject(value, "plans")
	if err != nil {
		return nil, err
	}
	if err := validateConfigIdentifiers(raw, "plans"); err != nil {
		return nil, err
	}
	subscriptionPlans := commerce.subscriptionPlans()
	var bucketPriorities map[int]struct{}
	plans := make(map[string]PlanDefinition, len(raw))
	for _, key := range sortedConfigKeys(raw) {
		path := "plans." + key
		planRaw, err := configObject(raw[key], path)
		if err != nil {
			return nil, err
		}
		displayName, err := configString(planRaw["display_name"], path+".display_name")
		if err != nil {
			return nil, err
		}
		rank, err := configWithDefault(planRaw, path, "rank", 0, configInteger)
		if err != nil {
			return nil, err
		}
		tier, err := configWithDefault(planRaw, path, "tier", 0, configInteger)
		if err != nil {
			return nil, err
		}
		description, err := configOptional(planRaw, path, "description", configString)
		if err != nil {
			return nil, err
		}
		rateCard, err := configOptional(planRaw, path, "rate_card", configString)
		if err != nil {
			return nil, err
		}
		if rateCard != nil {
			if pricing == nil {
				return nil, newConfigError(fmt.Sprintf("plans.%s.rate_card references unknown rate card '%s'", key, *rateCard), nil)
			}
			if _, exists := pricing.RateCards[*rateCard]; !exists {
				return nil, newConfigError(fmt.Sprintf("plans.%s.rate_card references unknown rate card '%s'", key, *rateCard), nil)
			}
		}
		access := "none"
		allowedOperations := []string{}
		if input, exists := planRaw["allowed_operations"]; exists {
			if scalar, ok := input.(string); ok {
				if scalar != "all" && scalar != "none" {
					return nil, newConfigError(path+".allowed_operations is invalid", nil)
				}
				access = scalar
			} else {
				allowedOperations, err = configSliceStrings(input, path+".allowed_operations")
				if err != nil {
					return nil, err
				}
				if len(allowedOperations) == 0 {
					return nil, newConfigError(path+".allowed_operations must not be empty", nil)
				}
				access = "listed"
			}
		}
		if access == "all" {
			if pricing == nil || rateCard == nil {
				return nil, newConfigError(path+".allowed_operations=all requires pricing", nil)
			}
			for operation := range pricing.Operations {
				if !ResolvesOperation(pricing, *rateCard, operation) {
					return nil, newConfigError(path+" enables operation without pricing", nil)
				}
			}
		}
		seenOperations := map[string]struct{}{}
		for _, operation := range allowedOperations {
			if _, exists := seenOperations[operation]; exists {
				return nil, newConfigError(path+".allowed_operations must not contain duplicates", nil)
			}
			seenOperations[operation] = struct{}{}
			if err := validateConfigIdentifier(operation, path+".allowed_operations"); err != nil {
				return nil, err
			}
			if pricing == nil {
				return nil, newConfigError(fmt.Sprintf("plans.%s references unknown operation '%s'", key, operation), nil)
			}
			if _, exists := pricing.Operations[operation]; !exists {
				return nil, newConfigError(fmt.Sprintf("plans.%s references unknown operation '%s'", key, operation), nil)
			}
			if rateCard == nil || !ResolvesOperation(pricing, *rateCard, operation) {
				return nil, newConfigError(fmt.Sprintf("plans.%s enables '%s' without pricing", key, operation), nil)
			}
		}
		featuresRaw, err := configMap(planRaw, "features", path+".features")
		if err != nil {
			return nil, err
		}
		if err := validateConfigIdentifiers(featuresRaw, path+".features"); err != nil {
			return nil, err
		}
		features := make(map[string]any, len(featuresRaw))
		for featureKey, featureValue := range featuresRaw {
			definition, exists := entitlements.Features[featureKey]
			if !exists {
				return nil, newConfigError(fmt.Sprintf("plans.%s references unknown feature '%s'", key, featureKey), nil)
			}
			parsed, err := validatePlanFeatureValue(featureValue, definition, path+".features."+featureKey)
			if err != nil {
				return nil, err
			}
			features[featureKey] = parsed
		}
		quotasRaw, err := configMap(planRaw, "quotas", path+".quotas")
		if err != nil {
			return nil, err
		}
		if err := validateConfigIdentifiers(quotasRaw, path+".quotas"); err != nil {
			return nil, err
		}
		quotas := make(map[string]QuotaDefinition, len(quotasRaw))
		for quotaKey, quotaInput := range quotasRaw {
			quota, err := parseQuota(quotaInput, path+".quotas."+quotaKey, pricing)
			if err != nil {
				return nil, err
			}
			quotas[quotaKey] = quota
		}
		creditPolicy, err := configOptional(planRaw, path, "credit_policy", configString)
		if err != nil {
			return nil, err
		}
		if creditPolicy != nil {
			if _, exists := credits.Policies[*creditPolicy]; !exists {
				return nil, newConfigError(path+".credit_policy references unknown policy", nil)
			}
		}
		admissionPolicy, err := configOptional(planRaw, path, "admission_policy", configString)
		if err != nil {
			return nil, err
		}
		if admissionPolicy != nil {
			if _, exists := admission.Policies[*admissionPolicy]; !exists {
				return nil, newConfigError(path+".admission_policy references unknown policy", nil)
			}
		}
		allowance, err := configOptional(planRaw, path, "credit_allowance", parseCreditAllowance)
		if err != nil {
			return nil, err
		}
		if allowance != nil {
			if bucketPriorities == nil {
				bucketPriorities = mapBucketPriorities(credits.Buckets)
			}
			if _, priorityExists := bucketPriorities[allowance.Priority]; priorityExists {
				return nil, newConfigError(fmt.Sprintf("plans.%s.credit_allowance.priority conflicts with credit bucket priority %d", key, allowance.Priority), nil)
			}
			if credits.DefaultBucket == nil {
				return nil, newConfigError(fmt.Sprintf("plans.%s.credit_allowance requires credits.default_bucket", key), nil)
			}
		}
		defaultRollout := "immediate"
		_, subscriptionBacked := subscriptionPlans[key]
		if subscriptionBacked {
			defaultRollout = "next_renewal"
		}
		if input, exists := planRaw["evolution"]; exists && input != nil {
			evolution, err := configObject(input, path+".evolution")
			if err != nil {
				return nil, err
			}
			defaultRollout, err = configString(evolution["default_rollout"], path+".evolution.default_rollout")
			if err != nil {
				return nil, err
			}
		}
		if defaultRollout != "immediate" && defaultRollout != "next_renewal" && defaultRollout != "new_assignments_only" {
			return nil, newConfigError(path+".evolution.default_rollout is invalid", nil)
		}
		if defaultRollout == "next_renewal" && !subscriptionBacked {
			return nil, newConfigError(path+".evolution.default_rollout=next_renewal requires a subscription offer", nil)
		}
		plans[key] = PlanDefinition{
			DisplayName:       displayName,
			Rank:              rank,
			Tier:              tier,
			Description:       description,
			RateCard:          rateCard,
			AllowedOperations: allowedOperations,
			OperationAccess:   access,
			Features:          features,
			CreditAllowance:   allowance,
			Quotas:            quotas,
			CreditPolicy:      creditPolicy,
			AdmissionPolicy:   admissionPolicy,
			Evolution:         PlanEvolution{DefaultRollout: defaultRollout},
		}
	}
	return plans, nil
}

func mapBucketPriorities(buckets map[string]BucketDefinition) map[int]struct{} {
	priorities := make(map[int]struct{}, len(buckets))
	for _, bucket := range buckets {
		priorities[bucket.Priority] = struct{}{}
	}
	return priorities
}

func validatePlanFeatureValue(value any, definition FeatureDefinition, path string) (any, error) {
	switch definition.Type {
	case "boolean":
		return configBool(value, path)
	case "integer":
		integer, err := configInteger(value, path)
		if err != nil {
			return nil, err
		}
		if definition.Minimum != nil && integer < *definition.Minimum {
			return nil, newConfigError(path+" is below the feature minimum", nil)
		}
		if definition.Maximum != nil && integer > *definition.Maximum {
			return nil, newConfigError(path+" exceeds the feature maximum", nil)
		}
		return integer, nil
	case "enum":
		stringValue, err := configString(value, path)
		if err != nil {
			return nil, err
		}
		if !slices.Contains(definition.Values, stringValue) {
			return nil, newConfigError(path+" has an invalid enum value", nil)
		}
		return stringValue, nil
	case "string":
		stringValue, err := configString(value, path)
		if err != nil {
			return nil, err
		}
		if definition.Pattern != nil {
			matcher, compileErr := regexp2.Compile(*definition.Pattern, regexp2.ECMAScript)
			matched := false
			if compileErr == nil {
				matched, compileErr = matcher.MatchString(stringValue)
			}
			if compileErr != nil || !matched {
				return nil, newConfigError(path+" does not match the feature pattern", compileErr)
			}
		}
		return stringValue, nil
	default:
		return nil, newConfigError(path+" has an invalid feature definition", nil)
	}
}

func parseQuota(value any, path string, pricing *PricingConfig) (QuotaDefinition, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return QuotaDefinition{}, err
	}
	operation, err := configString(raw["operation"], path+".operation")
	if err != nil {
		return QuotaDefinition{}, err
	}
	measure, err := configString(raw["measure"], path+".measure")
	if err != nil {
		return QuotaDefinition{}, err
	}
	if pricing == nil || pricing.Operations[operation].Measures == nil || pricing.Operations[operation].Measures[measure].Unit == "" {
		return QuotaDefinition{}, newConfigError(path+" references an unknown operation measure", nil)
	}
	limit, err := configDecimal(raw["limit"], path+".limit")
	if err != nil {
		return QuotaDefinition{}, err
	}
	window, err := parseWindow(raw["window"], path+".window")
	if err != nil {
		return QuotaDefinition{}, err
	}
	enforcement, err := configString(raw["enforcement"], path+".enforcement")
	if err != nil {
		return QuotaDefinition{}, err
	}
	emitAtPercent := []int{100}
	if input, exists := raw["emit_at_percent"]; exists && input != nil {
		values, err := configArray(input, path+".emit_at_percent")
		if err != nil {
			return QuotaDefinition{}, err
		}
		emitAtPercent = make([]int, len(values))
		for index, threshold := range values {
			parsed, err := configInteger(threshold, fmt.Sprintf("%s.emit_at_percent[%d]", path, index))
			if err != nil {
				return QuotaDefinition{}, err
			}
			emitAtPercent[index] = parsed
		}
	}
	for index, threshold := range emitAtPercent {
		if threshold < 1 || threshold > 100 || (index > 0 && threshold <= emitAtPercent[index-1]) {
			return QuotaDefinition{}, newConfigError(path+".emit_at_percent must be unique, increasing, and between 1 and 100", nil)
		}
	}
	return QuotaDefinition{
		Operation: operation, Measure: measure, Limit: limit, Window: window,
		Enforcement: enforcement, EmitAtPercent: emitAtPercent,
	}, nil
}

func parseCreditAllowance(value any, path string) (CreditAllowance, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return CreditAllowance{}, err
	}
	amount, err := configDecimal(raw["amount"], path+".amount")
	if err != nil {
		return CreditAllowance{}, err
	}
	priority, err := configInteger(raw["priority"], path+".priority")
	if err != nil {
		return CreditAllowance{}, err
	}
	if priority < 0 {
		return CreditAllowance{}, newConfigError(path+".priority must be non-negative", nil)
	}
	window, err := parseWindow(raw["window"], path+".window")
	if err != nil {
		return CreditAllowance{}, err
	}
	return CreditAllowance{Amount: amount, Priority: priority, Window: window}, nil
}

// LoadCatalogRollout parses the small one-release manifest used during
// catalog activation. It accepts either snake_case or Go-style includePinned
// for interoperability with programmatic callers.
func LoadCatalogRollout(value map[string]any) (CatalogRollout, error) {
	for key := range value {
		if key != "plans" {
			return CatalogRollout{}, newConfigError("rollout contains unknown field '"+key+"'", nil)
		}
	}
	plansRaw, err := configMap(value, "plans", "rollout.plans")
	if err != nil {
		return CatalogRollout{}, err
	}
	plans := make(map[string]PlanRollout, len(plansRaw))
	for key, input := range plansRaw {
		if err := validateConfigIdentifier(key, "rollout.plans."+key); err != nil {
			return CatalogRollout{}, err
		}
		path := "rollout.plans." + key
		raw, err := configObject(input, path)
		if err != nil {
			return CatalogRollout{}, err
		}
		for field := range raw {
			if field != "effective" && field != "include_pinned" && field != "includePinned" {
				return CatalogRollout{}, newConfigError(path+" contains unknown field '"+field+"'", nil)
			}
		}
		effective, err := configString(raw["effective"], path+".effective")
		if err != nil {
			return CatalogRollout{}, err
		}
		if effective != "immediate" && effective != "next_renewal" && effective != "new_assignments_only" {
			return CatalogRollout{}, newConfigError(path+".effective must be immediate, next_renewal, or new_assignments_only", nil)
		}
		_, hasSnake := raw["include_pinned"]
		_, hasCamel := raw["includePinned"]
		if hasSnake && hasCamel {
			return CatalogRollout{}, newConfigError(path+" must not set both include_pinned and includePinned", nil)
		}
		pinnedKey := "include_pinned"
		if hasCamel {
			pinnedKey = "includePinned"
		}
		includePinned, err := configWithDefault(raw, path, pinnedKey, false, configBool)
		if err != nil {
			return CatalogRollout{}, err
		}
		plans[key] = PlanRollout{Effective: effective, IncludePinned: includePinned}
	}
	return CatalogRollout{Plans: plans}, nil
}

// ValidateCatalogRollout checks a rollout against the parsed target catalog.
func ValidateCatalogRollout(config *BursarConfig, rollout CatalogRollout) (CatalogRollout, error) {
	if config == nil {
		return CatalogRollout{}, newConfigError("catalog configuration is required", nil)
	}
	subscriptionPlans := config.Commerce.subscriptionPlans()
	for key, policy := range rollout.Plans {
		if _, exists := config.Plans[key]; !exists {
			return CatalogRollout{}, newConfigError("rollout.plans references unknown plan '"+key+"'", nil)
		}
		if policy.Effective == "next_renewal" {
			if _, exists := subscriptionPlans[key]; !exists {
				return CatalogRollout{}, newConfigError("rollout.plans."+key+".effective=next_renewal requires a subscription offer", nil)
			}
		}
	}
	return rollout, nil
}
