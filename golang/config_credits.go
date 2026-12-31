package bursar

import (
	"fmt"
	"strings"

	"github.com/dlclark/regexp2"
)

func parseCredits(value any) (CreditsConfig, error) {
	raw, err := configObject(value, "credits")
	if err != nil {
		return CreditsConfig{}, err
	}
	bucketsRaw, err := configMap(raw, "buckets", "credits.buckets")
	if err != nil {
		return CreditsConfig{}, err
	}
	policiesRaw, err := configMap(raw, "policies", "credits.policies")
	if err != nil {
		return CreditsConfig{}, err
	}
	programsRaw, err := configMap(raw, "grant_programs", "credits.grant_programs")
	if err != nil {
		return CreditsConfig{}, err
	}
	for path, items := range map[string]map[string]any{
		"credits.buckets": bucketsRaw, "credits.policies": policiesRaw, "credits.grant_programs": programsRaw,
	} {
		if err := validateConfigIdentifiers(items, path); err != nil {
			return CreditsConfig{}, err
		}
	}
	buckets := make(map[string]BucketDefinition, len(bucketsRaw))
	for _, key := range sortedConfigKeys(bucketsRaw) {
		bucket, err := configObject(bucketsRaw[key], "credits.buckets."+key)
		if err != nil {
			return CreditsConfig{}, err
		}
		priority, err := configInteger(bucket["priority"], "credits.buckets."+key+".priority")
		if err != nil {
			return CreditsConfig{}, err
		}
		expiry, err := configWithDefault(bucket, "credits.buckets."+key, "expiry", ExpiryPolicy{Type: "never"}, parseExpiry)
		if err != nil {
			return CreditsConfig{}, err
		}
		if expiry.Type == "subscription_end" {
			return CreditsConfig{}, newConfigError("credits.buckets."+key+".expiry cannot be subscription_end", nil)
		}
		buckets[key] = BucketDefinition{Priority: priority, Expiry: expiry}
	}
	priorities := make(map[int]string, len(buckets))
	for key, bucket := range buckets {
		if previous, exists := priorities[bucket.Priority]; exists {
			return CreditsConfig{}, newConfigError(fmt.Sprintf("credits bucket priorities must be unique (%s and %s)", previous, key), nil)
		}
		priorities[bucket.Priority] = key
	}
	defaultBucket, err := configOptional(raw, "credits", "default_bucket", configString)
	if err != nil {
		return CreditsConfig{}, err
	}
	if defaultBucket != nil {
		if _, exists := buckets[*defaultBucket]; !exists {
			return CreditsConfig{}, newConfigError("credits.default_bucket references an unknown bucket", nil)
		}
	}
	policies := make(map[string]CreditPolicy, len(policiesRaw))
	for _, key := range sortedConfigKeys(policiesRaw) {
		policy, err := configObject(policiesRaw[key], "credits.policies."+key)
		if err != nil {
			return CreditsConfig{}, err
		}
		typeValue, err := configString(policy["type"], "credits.policies."+key+".type")
		if err != nil {
			return CreditsConfig{}, err
		}
		parsed := CreditPolicy{Type: typeValue}
		if typeValue == "credit_line" {
			limit, err := configDecimal(policy["limit"], "credits.policies."+key+".limit")
			if err != nil {
				return CreditsConfig{}, err
			}
			parsed.Limit = &limit
		}
		policies[key] = parsed
	}
	grantPrograms := make(map[string]GrantProgram, len(programsRaw))
	for _, key := range sortedConfigKeys(programsRaw) {
		program, err := parseGrantProgram(key, programsRaw[key], buckets)
		if err != nil {
			return CreditsConfig{}, err
		}
		grantPrograms[key] = program
	}
	var display *CreditDisplay
	if input, exists := raw["display"]; exists && input != nil {
		displayRaw, err := configObject(input, "credits.display")
		if err != nil {
			return CreditsConfig{}, err
		}
		currency, err := configString(displayRaw["currency"], "credits.display.currency")
		if err != nil {
			return CreditsConfig{}, err
		}
		units, err := configDecimal(displayRaw["units_per_major"], "credits.display.units_per_major")
		if err != nil {
			return CreditsConfig{}, err
		}
		display = &CreditDisplay{Currency: strings.ToUpper(currency), UnitsPerMajor: units}
	}
	return CreditsConfig{
		Buckets:       buckets,
		DefaultBucket: defaultBucket,
		Policies:      policies,
		GrantPrograms: grantPrograms,
		Display:       display,
	}, nil
}

func parseGrantProgram(key string, value any, buckets map[string]BucketDefinition) (GrantProgram, error) {
	path := "credits.grant_programs." + key
	raw, err := configObject(value, path)
	if err != nil {
		return GrantProgram{}, err
	}
	trigger, err := configString(raw["trigger"], path+".trigger")
	if err != nil {
		return GrantProgram{}, err
	}
	awardsRaw, err := configArray(raw["awards"], path+".awards")
	if err != nil {
		return GrantProgram{}, err
	}
	awards := make([]GrantAward, 0, len(awardsRaw))
	for index, input := range awardsRaw {
		awardPath := fmt.Sprintf("%s.awards[%d]", path, index)
		awardRaw, err := configObject(input, awardPath)
		if err != nil {
			return GrantProgram{}, err
		}
		recipient, err := configWithDefault(awardRaw, awardPath, "recipient", "subject", configString)
		if err != nil {
			return GrantProgram{}, err
		}
		amount, err := configDecimal(awardRaw["amount"], awardPath+".amount")
		if err != nil {
			return GrantProgram{}, err
		}
		bucket, err := configString(awardRaw["bucket"], awardPath+".bucket")
		if err != nil {
			return GrantProgram{}, err
		}
		if _, exists := buckets[bucket]; !exists {
			return GrantProgram{}, newConfigError(fmt.Sprintf("grant program '%s' references unknown bucket '%s'", key, bucket), nil)
		}
		expiry, err := configOptional(awardRaw, awardPath, "expiry", parseExpiry)
		if err != nil {
			return GrantProgram{}, err
		}
		if expiry != nil && expiry.Type == "subscription_end" {
			return GrantProgram{}, newConfigError(fmt.Sprintf("grant program '%s' cannot use subscription_end expiry", key), nil)
		}
		awards = append(awards, GrantAward{Recipient: recipient, Amount: amount, Bucket: bucket, Expiry: expiry})
	}
	eligibilityRaw, err := configMap(raw, "eligibility", path+".eligibility")
	if err != nil {
		return GrantProgram{}, err
	}
	plans, err := configWithDefault(eligibilityRaw, path+".eligibility", "plans", []string{}, configSliceStrings)
	if err != nil {
		return GrantProgram{}, err
	}
	regions, err := parseRegions(eligibilityRaw, path+".eligibility")
	if err != nil {
		return GrantProgram{}, err
	}
	if trigger != "referral_completed" {
		for _, award := range awards {
			if award.Recipient == "referrer" {
				return GrantProgram{}, newConfigError(fmt.Sprintf("grant program '%s' referrer awards require referral_completed", key), nil)
			}
		}
	}
	maxAwards, err := configWithDefault(raw, path, "max_awards_per_subject", 1, configInteger)
	if err != nil {
		return GrantProgram{}, err
	}
	idempotencyScope, err := configWithDefault(raw, path, "idempotency_scope", "subject", configString)
	if err != nil {
		return GrantProgram{}, err
	}
	availability, err := configOptional(raw, path, "availability", parseAvailability)
	if err != nil {
		return GrantProgram{}, err
	}
	return GrantProgram{
		Trigger:             trigger,
		Awards:              awards,
		Availability:        availability,
		EligibilityPlans:    plans,
		EligibilityRegions:  regions,
		MaxAwardsPerSubject: maxAwards,
		IdempotencyScope:    idempotencyScope,
	}, nil
}

func parseEntitlements(value any) (EntitlementsConfig, error) {
	if value == nil {
		return EntitlementsConfig{Features: map[string]FeatureDefinition{}}, nil
	}
	raw, err := configObject(value, "entitlements")
	if err != nil {
		return EntitlementsConfig{}, err
	}
	featuresRaw, err := configMap(raw, "features", "entitlements.features")
	if err != nil {
		return EntitlementsConfig{}, err
	}
	if err := validateConfigIdentifiers(featuresRaw, "entitlements.features"); err != nil {
		return EntitlementsConfig{}, err
	}
	features := make(map[string]FeatureDefinition, len(featuresRaw))
	for _, key := range sortedConfigKeys(featuresRaw) {
		path := "entitlements.features." + key
		rawFeature, err := configObject(featuresRaw[key], path)
		if err != nil {
			return EntitlementsConfig{}, err
		}
		typeValue, err := configString(rawFeature["type"], path+".type")
		if err != nil {
			return EntitlementsConfig{}, err
		}
		definition := FeatureDefinition{Type: typeValue, Default: rawFeature["default"]}
		switch typeValue {
		case "boolean":
			if _, err := configBool(definition.Default, path+".default"); err != nil {
				return EntitlementsConfig{}, err
			}
		case "enum":
			values, err := configSliceStrings(rawFeature["values"], path+".values")
			if err != nil {
				return EntitlementsConfig{}, err
			}
			defaultValue, err := configString(definition.Default, path+".default")
			if err != nil {
				return EntitlementsConfig{}, err
			}
			seen := map[string]struct{}{}
			found := false
			for _, item := range values {
				if _, exists := seen[item]; exists {
					return EntitlementsConfig{}, newConfigError(path+".values must be unique", nil)
				}
				seen[item] = struct{}{}
				found = found || item == defaultValue
			}
			if !found {
				return EntitlementsConfig{}, newConfigError(path+".default must be one of values", nil)
			}
			definition.Values = values
		case "integer":
			defaultValue, err := configInteger(definition.Default, path+".default")
			if err != nil {
				return EntitlementsConfig{}, err
			}
			definition.Default = defaultValue
			minimum, err := configOptional(rawFeature, path, "minimum", configInteger)
			if err != nil {
				return EntitlementsConfig{}, err
			}
			maximum, err := configOptional(rawFeature, path, "maximum", configInteger)
			if err != nil {
				return EntitlementsConfig{}, err
			}
			if minimum != nil && maximum != nil && *minimum > *maximum {
				return EntitlementsConfig{}, newConfigError(path+".minimum cannot exceed maximum", nil)
			}
			if minimum != nil && defaultValue < *minimum {
				return EntitlementsConfig{}, newConfigError(path+".default is below minimum", nil)
			}
			if maximum != nil && defaultValue > *maximum {
				return EntitlementsConfig{}, newConfigError(path+".default exceeds maximum", nil)
			}
			definition.Minimum, definition.Maximum = minimum, maximum
		case "string":
			defaultValue, err := configString(definition.Default, path+".default")
			if err != nil {
				return EntitlementsConfig{}, err
			}
			if pattern, err := configOptional(rawFeature, path, "pattern", configString); err != nil {
				return EntitlementsConfig{}, err
			} else if pattern != nil {
				matcher, err := regexp2.Compile(*pattern, regexp2.ECMAScript)
				if err != nil {
					return EntitlementsConfig{}, newConfigError(path+".pattern must be a valid regular expression", err)
				}
				matches, err := matcher.MatchString(defaultValue)
				if err != nil || !matches {
					return EntitlementsConfig{}, newConfigError(path+".default does not match pattern", err)
				}
				definition.Pattern = pattern
			}
		default:
			return EntitlementsConfig{}, newConfigError(path+".type is invalid", nil)
		}
		features[key] = definition
	}
	return EntitlementsConfig{Features: features}, nil
}

func parseAdmission(value any) (AdmissionConfig, error) {
	if value == nil {
		return AdmissionConfig{Policies: map[string]AdmissionPolicy{}}, nil
	}
	raw, err := configObject(value, "admission")
	if err != nil {
		return AdmissionConfig{}, err
	}
	policiesRaw, err := configMap(raw, "policies", "admission.policies")
	if err != nil {
		return AdmissionConfig{}, err
	}
	if err := validateConfigIdentifiers(policiesRaw, "admission.policies"); err != nil {
		return AdmissionConfig{}, err
	}
	policies := make(map[string]AdmissionPolicy, len(policiesRaw))
	for _, key := range sortedConfigKeys(policiesRaw) {
		path := "admission.policies." + key
		policyRaw, err := configObject(policiesRaw[key], path)
		if err != nil {
			return AdmissionConfig{}, err
		}
		maxInFlight, err := configOptional(policyRaw, path, "max_in_flight", configInteger)
		if err != nil {
			return AdmissionConfig{}, err
		}
		operationsRaw, err := configMap(policyRaw, "operations", path+".operations")
		if err != nil {
			return AdmissionConfig{}, err
		}
		if err := validateConfigIdentifiers(operationsRaw, path+".operations"); err != nil {
			return AdmissionConfig{}, err
		}
		operations := make(map[string]OperationAdmission, len(operationsRaw))
		for operation, input := range operationsRaw {
			definition, err := configObject(input, path+".operations."+operation)
			if err != nil {
				return AdmissionConfig{}, err
			}
			max, err := configInteger(definition["max_in_flight"], path+".operations."+operation+".max_in_flight")
			if err != nil {
				return AdmissionConfig{}, err
			}
			operations[operation] = OperationAdmission{MaxInFlight: max}
		}
		var deferred map[string]string
		if policyRaw["deferred_settlement"] != nil {
			mapping, err := configMap(policyRaw, "deferred_settlement", path+".deferred_settlement")
			if err != nil {
				return AdmissionConfig{}, err
			}
			if err := validateConfigIdentifiers(mapping, path+".deferred_settlement"); err != nil {
				return AdmissionConfig{}, err
			}
			deferred = make(map[string]string, len(mapping))
			for operation, value := range mapping {
				feature, err := configString(value, path+".deferred_settlement."+operation)
				if err != nil {
					return AdmissionConfig{}, err
				}
				deferred[operation] = feature
			}
		}
		policies[key] = AdmissionPolicy{MaxInFlight: maxInFlight, Operations: operations, DeferredSettlement: deferred}
	}
	return AdmissionConfig{Policies: policies}, nil
}
