package bursar

import "fmt"

func parseCommerce(value any, credits CreditsConfig) (CommerceConfig, error) {
	if value == nil {
		return CommerceConfig{Providers: map[string]ProviderDefinition{}, Offers: map[string]CommerceOffer{}, SubscriptionChanges: map[string]SubscriptionChangePolicy{}}, nil
	}
	raw, err := configObject(value, "commerce")
	if err != nil {
		return CommerceConfig{}, err
	}
	providersRaw, err := configMap(raw, "providers", "commerce.providers")
	if err != nil {
		return CommerceConfig{}, err
	}
	offersRaw, err := configMap(raw, "offers", "commerce.offers")
	if err != nil {
		return CommerceConfig{}, err
	}
	if err := validateConfigIdentifiers(providersRaw, "commerce.providers"); err != nil {
		return CommerceConfig{}, err
	}
	if err := validateConfigIdentifiers(offersRaw, "commerce.offers"); err != nil {
		return CommerceConfig{}, err
	}
	providers := make(map[string]ProviderDefinition, len(providersRaw))
	for _, key := range sortedConfigKeys(providersRaw) {
		path := "commerce.providers." + key
		providerRaw, err := configObject(providersRaw[key], path)
		if err != nil {
			return CommerceConfig{}, err
		}
		typeValue, err := configString(providerRaw["type"], path+".type")
		if err != nil {
			return CommerceConfig{}, err
		}
		provider := ProviderDefinition{Type: typeValue}
		if typeValue == "custom" {
			adapter, err := configString(providerRaw["adapter"], path+".adapter")
			if err != nil {
				return CommerceConfig{}, err
			}
			provider.Adapter = &adapter
		}
		providers[key] = provider
	}
	offers := make(map[string]CommerceOffer, len(offersRaw))
	seenProviderObjects := map[string]struct{}{}
	for _, key := range sortedConfigKeys(offersRaw) {
		offer, err := parseCommerceOffer(key, offersRaw[key], providers, credits, seenProviderObjects)
		if err != nil {
			return CommerceConfig{}, err
		}
		offers[key] = offer
	}
	subscriptionChanges, err := parseSubscriptionChanges(raw["subscription_changes"])
	if err != nil {
		return CommerceConfig{}, err
	}
	var autoRecharge *AutoRechargeGuardrails
	if input, exists := raw["auto_recharge"]; exists && input != nil {
		parsed, err := parseAutoRecharge(input, offers)
		if err != nil {
			return CommerceConfig{}, err
		}
		autoRecharge = &parsed
	}
	return CommerceConfig{
		Providers: providers, Offers: offers, SubscriptionChanges: subscriptionChanges, AutoRecharge: autoRecharge,
	}, nil
}

func parseProviderReference(value any, path string) (ProviderReference, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return ProviderReference{}, err
	}
	kind, err := configString(raw["type"], path+".type")
	if err != nil {
		return ProviderReference{}, err
	}
	ref := ProviderReference{Type: kind}
	var field string
	switch kind {
	case "stripe_price", "paddle_price":
		field = "price_id"
	case "dodo_product":
		field = "product_id"
	case "custom_object":
		field = "external_id"
		objectKind, err := configString(raw["object_kind"], path+".object_kind")
		if err != nil {
			return ProviderReference{}, err
		}
		ref.ObjectKind = &objectKind
	default:
		return ProviderReference{}, newConfigError(path+".type is invalid", nil)
	}
	var id ProviderID
	if obj, ok := raw[field].(map[string]any); ok {
		bindings := make(map[ProviderEnvironment]string, len(obj))
		for env, v := range obj {
			text, err := configString(v, path+"."+field+"."+env)
			if err != nil {
				return ProviderReference{}, err
			}
			bindings[ProviderEnvironment(env)] = text
		}
		id = BoundProviderID(bindings)
	} else {
		text, err := configString(raw[field], path+"."+field)
		if err != nil {
			return ProviderReference{}, err
		}
		id = ScalarProviderID(text)
	}
	switch kind {
	case "stripe_price", "paddle_price":
		ref.PriceID = id
	case "dodo_product":
		ref.ProductID = id
	case "custom_object":
		ref.ExternalID = id
	}

	return ref, nil
}

// ResolveProviderReference selects only the configured environment for an operation.
func ResolveProviderReference(ref ProviderReference, environment ProviderEnvironment) (ProviderReference, error) {
	for _, id := range []*ProviderID{&ref.PriceID, &ref.ProductID, &ref.ExternalID} {
		if id.value == nil {
			continue
		}
		value, err := id.Resolve(environment)
		if err != nil {
			return ref, err
		}
		*id = ScalarProviderID(value)
	}
	return ref, nil
}

func providerReferenceExternalID(ref ProviderReference) string {
	return firstNonEmpty(ref.PriceID.scalar(), ref.ProductID.scalar(), ref.ExternalID.scalar())
}

func providerReferenceCompatible(provider ProviderDefinition, reference ProviderReference) bool {
	return (provider.Type == "stripe" && reference.Type == "stripe_price") ||
		(provider.Type == "paddle" && reference.Type == "paddle_price") ||
		(provider.Type == "dodo" && reference.Type == "dodo_product") ||
		(provider.Type == "custom" && reference.Type == "custom_object")
}

func parseCommerceOffer(
	key string,
	value any,
	providers map[string]ProviderDefinition,
	credits CreditsConfig,
	seenProviderObjects map[string]struct{},
) (CommerceOffer, error) {
	path := "commerce.offers." + key
	raw, err := configObject(value, path)
	if err != nil {
		return CommerceOffer{}, err
	}
	typeValue, err := configString(raw["type"], path+".type")
	if err != nil {
		return CommerceOffer{}, err
	}
	displayName, err := configString(raw["display_name"], path+".display_name")
	if err != nil {
		return CommerceOffer{}, err
	}
	description, err := configOptional(raw, path, "description", configString)
	if err != nil {
		return CommerceOffer{}, err
	}
	sortOrder, err := configWithDefault(raw, path, "sort_order", 0, configInteger)
	if err != nil {
		return CommerceOffer{}, err
	}
	availability, err := configOptional(raw, path, "availability", parseAvailability)
	if err != nil {
		return CommerceOffer{}, err
	}
	priceRaw, err := configObject(raw["price"], path+".price")
	if err != nil {
		return CommerceOffer{}, err
	}
	amountMinor, err := configInt64(priceRaw["amount_minor"], path+".price.amount_minor")
	if err != nil {
		return CommerceOffer{}, err
	}
	currency, err := configString(priceRaw["currency"], path+".price.currency")
	if err != nil {
		return CommerceOffer{}, err
	}
	if !isCurrencyCode(currency) {
		return CommerceOffer{}, newConfigError(path+".price.currency must be an uppercase ISO-4217 currency code", nil)
	}
	taxBehavior, err := configWithDefault(priceRaw, path+".price", "tax_behavior", "unspecified", configString)
	if err != nil {
		return CommerceOffer{}, err
	}
	referencesRaw, err := configObject(raw["providers"], path+".providers")
	if err != nil {
		return CommerceOffer{}, err
	}
	references := make(map[string]ProviderReference, len(referencesRaw))
	for providerKey, input := range referencesRaw {
		provider, exists := providers[providerKey]
		if !exists {
			return CommerceOffer{}, newConfigError(path+" references unknown provider", nil)
		}
		reference, err := parseProviderReference(input, path+".providers."+providerKey)
		if err != nil {
			return CommerceOffer{}, err
		}
		if !providerReferenceCompatible(provider, reference) {
			return CommerceOffer{}, newConfigError(path+" has incompatible provider reference", nil)
		}
		// A scalar occupies every environment; maps occupy only their named environments.
		for _, env := range []ProviderEnvironment{"test", "live", "sandbox"} {
			selected, err := ResolveProviderReference(reference, env)
			if err != nil {
				continue
			}
			uniqueKey := providerKey + "/" + string(env) + "/" + providerReferenceExternalID(selected)
			if _, exists := seenProviderObjects[uniqueKey]; exists {
				return CommerceOffer{}, newConfigError("duplicate provider object reference "+uniqueKey, nil)
			}
			seenProviderObjects[uniqueKey] = struct{}{}
		}
		references[providerKey] = reference
	}
	offer := CommerceOffer{
		Type: typeValue, DisplayName: displayName, Description: description, SortOrder: sortOrder,
		Availability: availability, Price: OfferPrice{AmountMinor: amountMinor, Currency: currency, TaxBehavior: taxBehavior}, Providers: references,
	}
	switch typeValue {
	case "subscription":
		plan, err := configString(raw["plan"], path+".plan")
		if err != nil {
			return CommerceOffer{}, err
		}
		billingInterval, err := parseBillingInterval(raw["billing_interval"], path+".billing_interval")
		if err != nil {
			return CommerceOffer{}, err
		}
		offer.Plan, offer.BillingInterval = &plan, &billingInterval
		offer.Trial, err = configOptional(raw, path, "trial", parseBillingInterval)
		if err != nil {
			return CommerceOffer{}, err
		}
		if trial := offer.Trial; trial != nil {
			for key := range references {
				if providers[key].Type == "paddle" && (trial.Count < 1 || !oneOf(trial.Unit, "day", "week") ||
					trial.Unit == "week" && int64(trial.Count) > safeIntegerMax/7) {
					return CommerceOffer{}, newConfigError(path+".trial requires a positive day or week interval for Paddle", nil)
				}
			}
		}
		if input, exists := raw["cycle_grant"]; exists && input != nil {
			grant, err := parseCycleGrant(input, path+".cycle_grant", credits)
			if err != nil {
				return CommerceOffer{}, err
			}
			offer.CycleGrant = &grant
		}
	case "topup":
		creditsPerUnit, err := configDecimal(raw["credits_per_unit"], path+".credits_per_unit")
		if err != nil {
			return CommerceOffer{}, err
		}
		bucket, err := configString(raw["bucket"], path+".bucket")
		if err != nil {
			return CommerceOffer{}, err
		}
		if _, exists := credits.Buckets[bucket]; !exists {
			return CommerceOffer{}, newConfigError(path+".bucket references unknown bucket", nil)
		}
		quantity, err := parseOfferQuantity(raw["quantity"], path+".quantity")
		if err != nil {
			return CommerceOffer{}, err
		}
		offer.CreditsPerUnit, offer.Bucket, offer.Quantity = &creditsPerUnit, &bucket, &quantity
		offer.LotBehavior, err = configWithDefault(raw, path, "lot_behavior", "separate_lots", configString)
		if err != nil {
			return CommerceOffer{}, err
		}
		offer.Expiry, err = configOptional(raw, path, "expiry", parseExpiry)
		if err != nil {
			return CommerceOffer{}, err
		}
		if offer.Expiry != nil && offer.Expiry.Type == "subscription_end" {
			return CommerceOffer{}, newConfigError(path+" top-up cannot use subscription_end expiry", nil)
		}
	default:
		return CommerceOffer{}, newConfigError(path+".type is invalid", nil)
	}
	return offer, nil
}

func parseOfferQuantity(value any, path string) (OfferQuantity, error) {
	if value == nil {
		return OfferQuantity{Minimum: 1, Maximum: 1, Default: 1}, nil
	}
	raw, err := configObject(value, path)
	if err != nil {
		return OfferQuantity{}, err
	}
	minimum, err := configWithDefault(raw, path, "minimum", 1, configInteger)
	if err != nil {
		return OfferQuantity{}, err
	}
	maximum, err := configWithDefault(raw, path, "maximum", 1, configInteger)
	if err != nil {
		return OfferQuantity{}, err
	}
	defaultValue, err := configWithDefault(raw, path, "default", 1, configInteger)
	if err != nil {
		return OfferQuantity{}, err
	}
	if minimum > maximum || defaultValue < minimum || defaultValue > maximum {
		return OfferQuantity{}, newConfigError(path+" requires minimum <= default <= maximum", nil)
	}
	return OfferQuantity{Minimum: minimum, Maximum: maximum, Default: defaultValue}, nil
}

func parseCycleGrant(value any, path string, credits CreditsConfig) (CycleGrant, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return CycleGrant{}, err
	}
	amount, err := configDecimal(raw["amount"], path+".amount")
	if err != nil {
		return CycleGrant{}, err
	}
	bucket, err := configString(raw["bucket"], path+".bucket")
	if err != nil {
		return CycleGrant{}, err
	}
	if _, exists := credits.Buckets[bucket]; !exists {
		return CycleGrant{}, newConfigError(path+" references unknown bucket", nil)
	}
	renewal, err := configString(raw["renewal"], path+".renewal")
	if err != nil {
		return CycleGrant{}, err
	}
	expiry, err := configWithDefault(raw, path, "expiry", ExpiryPolicy{Type: "subscription_end"}, parseExpiry)
	if err != nil {
		return CycleGrant{}, err
	}
	return CycleGrant{Amount: amount, Bucket: bucket, Renewal: renewal, Expiry: expiry}, nil
}

func parseSubscriptionChanges(value any) (map[string]SubscriptionChangePolicy, error) {
	result := map[string]SubscriptionChangePolicy{}
	if value == nil {
		return result, nil
	}
	raw, err := configObject(value, "commerce.subscription_changes")
	if err != nil {
		return nil, err
	}
	for _, classification := range []string{"upgrade", "downgrade", "lateral", "cadence_change"} {
		input, exists := raw[classification]
		if !exists || input == nil {
			continue
		}
		path := "commerce.subscription_changes." + classification
		policyRaw, err := configObject(input, path)
		if err != nil {
			return nil, err
		}
		effective, err := configString(policyRaw["effective"], path+".effective")
		if err != nil {
			return nil, err
		}
		proration, err := configString(policyRaw["proration"], path+".proration")
		if err != nil {
			return nil, err
		}
		paymentFailure, err := configWithDefault(policyRaw, path, "payment_failure", "prevent_change", configString)
		if err != nil {
			return nil, err
		}
		result[classification] = SubscriptionChangePolicy{Effective: effective, Proration: proration, PaymentFailure: paymentFailure}
	}
	return result, nil
}

func parseAutoRecharge(value any, offers map[string]CommerceOffer) (AutoRechargeGuardrails, error) {
	raw, err := configObject(value, "commerce.auto_recharge")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	eligibleTopups, err := configSliceStrings(raw["eligible_topups"], "commerce.auto_recharge.eligible_topups")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	var currency string
	for _, key := range eligibleTopups {
		offer, exists := offers[key]
		if !exists || offer.Type != "topup" {
			return AutoRechargeGuardrails{}, newConfigError(fmt.Sprintf("commerce.auto_recharge references non-top-up offer '%s'", key), nil)
		}
		if currency == "" {
			currency = offer.Price.Currency
		} else if currency != offer.Price.Currency {
			return AutoRechargeGuardrails{}, newConfigError("commerce.auto_recharge eligible top-ups must use one currency", nil)
		}
	}
	thresholdRaw, err := configObject(raw["balance_below"], "commerce.auto_recharge.balance_below")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	minimum, err := configDecimal(thresholdRaw["minimum"], "commerce.auto_recharge.balance_below.minimum")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	maximum, err := configDecimal(thresholdRaw["maximum"], "commerce.auto_recharge.balance_below.maximum")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	defaultValue, err := configDecimal(thresholdRaw["default"], "commerce.auto_recharge.balance_below.default")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	if minimum.GreaterThan(maximum) || defaultValue.LessThan(minimum) || defaultValue.GreaterThan(maximum) {
		return AutoRechargeGuardrails{}, newConfigError("commerce.auto_recharge.balance_below requires minimum <= default <= maximum", nil)
	}
	rearmAbove, err := configDecimal(raw["rearm_above"], "commerce.auto_recharge.rearm_above")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	if !rearmAbove.GreaterThan(maximum) {
		return AutoRechargeGuardrails{}, newConfigError("commerce.auto_recharge.rearm_above must exceed balance_below.maximum", nil)
	}
	quantity, err := parseOfferQuantity(raw["quantity"], "commerce.auto_recharge.quantity")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	for _, key := range eligibleTopups {
		offer := offers[key]
		if offer.Quantity == nil || quantity.Minimum < offer.Quantity.Minimum || quantity.Maximum > offer.Quantity.Maximum {
			return AutoRechargeGuardrails{}, newConfigError(fmt.Sprintf("commerce.auto_recharge.quantity must fit commerce.offers.%s.quantity", key), nil)
		}
	}
	limitsRaw, err := configObject(raw["limits"], "commerce.auto_recharge.limits")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	maxPurchases, err := configInteger(limitsRaw["max_purchases"], "commerce.auto_recharge.limits.max_purchases")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	window, err := parseWindow(limitsRaw["window"], "commerce.auto_recharge.limits.window")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	if window.Type == "plan_assignment" {
		return AutoRechargeGuardrails{}, newConfigError("commerce.auto_recharge.limits.window must be calendar or rolling", nil)
	}
	maxChargeMinor, err := configInt64(limitsRaw["max_charge_minor"], "commerce.auto_recharge.limits.max_charge_minor")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	cooldown, err := parseDuration(limitsRaw["cooldown"], "commerce.auto_recharge.limits.cooldown")
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	maxConsecutiveFailures, err := configWithDefault(limitsRaw, "commerce.auto_recharge.limits", "max_consecutive_failures", 3, configInteger)
	if err != nil {
		return AutoRechargeGuardrails{}, err
	}
	return AutoRechargeGuardrails{
		EligibleTopups: eligibleTopups,
		BalanceBelow:   DecimalRange{Minimum: minimum, Maximum: maximum, Default: defaultValue},
		RearmAbove:     rearmAbove,
		Quantity:       quantity,
		Limits: AutoRechargeLimits{
			MaxPurchases: maxPurchases, Window: window, MaxChargeMinor: maxChargeMinor, Cooldown: cooldown,
			MaxConsecutiveFailure: maxConsecutiveFailures, FailureAction: "pause",
		},
	}, nil
}
