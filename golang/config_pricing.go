package bursar

import (
	"encoding/json"
	"fmt"
	"maps"
	"math"
	"slices"

	"github.com/shopspring/decimal"
)

func parseMatcherScalar(value any, definition DimensionDefinition, path string) (MatcherScalar, error) {
	switch definition.Type {
	case "boolean":
		return configBool(value, path+" matcher values")
	case "number":
		return configMatcherDecimal(value, path+" matcher values")
	case "string":
		return configString(value, path+" matcher values")
	default:
		return nil, newConfigError(path+" references an invalid dimension type", nil)
	}
}

// configMatcherDecimal accepts JSON numeric dimensions as well as decimal
// strings, matching the cross-SDK matcher contract. It never accepts a
// float64 financial amount: this helper is restricted to non-financial
// dimension predicates and preserves JSON numbers through json.Number.
func configMatcherDecimal(value any, path string) (Amount, error) {
	switch typed := value.(type) {
	case string:
		parsed, err := decimal.NewFromString(typed)
		if err != nil {
			return decimal.Zero, newConfigError(path+" must be a decimal", err)
		}
		return parsed, nil
	case json.Number:
		parsed, err := decimal.NewFromString(typed.String())
		if err != nil {
			return decimal.Zero, newConfigError(path+" must be a decimal", err)
		}
		return parsed, nil
	case int:
		return decimal.NewFromInt(int64(typed)), nil
	case int8:
		return decimal.NewFromInt(int64(typed)), nil
	case int16:
		return decimal.NewFromInt(int64(typed)), nil
	case int32:
		return decimal.NewFromInt(int64(typed)), nil
	case int64:
		return decimal.NewFromInt(typed), nil
	case uint:
		return decimal.NewFromString(fmt.Sprintf("%d", typed))
	case uint8:
		return decimal.NewFromInt(int64(typed)), nil
	case uint16:
		return decimal.NewFromInt(int64(typed)), nil
	case uint32:
		return decimal.NewFromInt(int64(typed)), nil
	case uint64:
		return decimal.NewFromString(fmt.Sprintf("%d", typed))
	case float64:
		if math.IsNaN(typed) || math.IsInf(typed, 0) {
			return decimal.Zero, newConfigError(path+" must be finite", nil)
		}
		return decimal.NewFromString(fmt.Sprintf("%g", typed))
	default:
		return decimal.Zero, newConfigError(path+" must be a decimal string or number", nil)
	}
}

func parseDimensionMatcher(value any, definition DimensionDefinition, path string) (DimensionMatcher, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return DimensionMatcher{}, err
	}
	op, err := configString(raw["op"], path+".op")
	if err != nil {
		return DimensionMatcher{}, err
	}
	matcher := DimensionMatcher{Op: op}
	switch op {
	case "eq":
		parsed, err := parseMatcherScalar(raw["value"], definition, path)
		if err != nil {
			return DimensionMatcher{}, err
		}
		matcher.Value = parsed
	case "in", "not_in":
		items, err := configArray(raw["values"], path+".values")
		if err != nil {
			return DimensionMatcher{}, err
		}
		matcher.Values = make([]MatcherScalar, 0, len(items))
		for index, item := range items {
			parsed, err := parseMatcherScalar(item, definition, fmt.Sprintf("%s.values[%d]", path, index))
			if err != nil {
				return DimensionMatcher{}, err
			}
			matcher.Values = append(matcher.Values, parsed)
		}
	case "prefix":
		if definition.Type != "string" {
			return DimensionMatcher{}, newConfigError(path+" prefix matcher requires a string dimension", nil)
		}
		parsed, err := configString(raw["value"], path+".value")
		if err != nil {
			return DimensionMatcher{}, err
		}
		matcher.Value = parsed
	case "range":
		if definition.Type != "number" {
			return DimensionMatcher{}, newConfigError(path+" range matcher requires a number dimension", nil)
		}
		for key, target := range map[string]**Amount{
			"gt": &matcher.GT, "gte": &matcher.GTE, "lt": &matcher.LT, "lte": &matcher.LTE,
		} {
			if input, exists := raw[key]; exists && input != nil {
				parsed, err := configDecimal(input, path+"."+key)
				if err != nil {
					return DimensionMatcher{}, err
				}
				*target = &parsed
			}
		}
		if matcher.GT == nil && matcher.GTE == nil && matcher.LT == nil && matcher.LTE == nil {
			return DimensionMatcher{}, newConfigError(path+" range matcher requires at least one bound", nil)
		}
		if matcher.GT != nil && matcher.GTE != nil {
			return DimensionMatcher{}, newConfigError(path+" range matcher cannot combine gt and gte", nil)
		}
		if matcher.LT != nil && matcher.LTE != nil {
			return DimensionMatcher{}, newConfigError(path+" range matcher cannot combine lt and lte", nil)
		}
		lower := matcher.GT
		if lower == nil {
			lower = matcher.GTE
		}
		upper := matcher.LT
		if upper == nil {
			upper = matcher.LTE
		}
		if lower != nil && upper != nil && !lower.LessThan(*upper) {
			return DimensionMatcher{}, newConfigError(path+" range matcher lower bound must be less than upper bound", nil)
		}
	default:
		return DimensionMatcher{}, newConfigError(path+".op is invalid", nil)
	}
	return matcher, nil
}

func parseTiers(value any, path string) ([]GraduatedTier, error) {
	inputs, err := configArray(value, path)
	if err != nil {
		return nil, err
	}
	tiers := make([]GraduatedTier, 0, len(inputs))
	for index, input := range inputs {
		tierPath := fmt.Sprintf("%s[%d]", path, index)
		raw, err := configObject(input, tierPath)
		if err != nil {
			return nil, err
		}
		rate, err := configDecimal(raw["rate"], tierPath+".rate")
		if err != nil {
			return nil, err
		}
		upTo, err := configOptional(raw, tierPath, "up_to", configDecimal)
		if err != nil {
			return nil, err
		}
		tiers = append(tiers, GraduatedTier{UpTo: upTo, Rate: rate})
	}
	if len(tiers) == 0 || tiers[len(tiers)-1].UpTo != nil {
		return nil, newConfigError("graduated and volume tiers must end with exactly one open-ended tier", nil)
	}
	var previous *Amount
	for _, tier := range tiers[:len(tiers)-1] {
		if tier.UpTo == nil {
			return nil, newConfigError("graduated and volume tiers must end with exactly one open-ended tier", nil)
		}
		if previous != nil && !previous.LessThan(*tier.UpTo) {
			return nil, newConfigError("graduated and volume tier bounds must be strictly increasing", nil)
		}
		previous = tier.UpTo
	}
	return tiers, nil
}

func parseCharge(value any, path string, depth int) (Charge, error) {
	if depth > 64 {
		return Charge{}, newConfigError(path+" exceeds the maximum nested charge depth", nil)
	}
	raw, err := configObject(value, path)
	if err != nil {
		return Charge{}, err
	}
	typeValue, err := configString(raw["type"], path+".type")
	if err != nil {
		return Charge{}, err
	}
	charge := Charge{Type: typeValue}
	switch typeValue {
	case "flat":
		charge.Amount, err = configDecimal(raw["amount"], path+".amount")
	case "per_unit":
		charge.Measure, err = configString(raw["measure"], path+".measure")
		if err == nil {
			charge.Rate, err = configDecimal(raw["rate"], path+".rate")
		}
		if err == nil {
			charge.UnitSize, err = configWithDefault(raw, path, "unit_size", decimal.NewFromInt(1), configDecimal)
		}
		if err == nil && !charge.UnitSize.GreaterThan(decimal.Zero) {
			err = newConfigError(path+".unit_size must be greater than zero", nil)
		}
	case "package":
		charge.Measure, err = configString(raw["measure"], path+".measure")
		if err == nil {
			charge.Units, err = configDecimal(raw["units"], path+".units")
		}
		if err == nil {
			charge.Amount, err = configDecimal(raw["amount"], path+".amount")
		}
		if err == nil {
			charge.Rounding, err = configWithDefault(raw, path, "rounding", "ceil", configString)
		}
		if err == nil && !charge.Units.GreaterThan(decimal.Zero) {
			err = newConfigError(path+".units must be greater than zero", nil)
		}
	case "graduated", "volume":
		charge.Measure, err = configString(raw["measure"], path+".measure")
		if err == nil {
			charge.Tiers, err = parseTiers(raw["tiers"], path+".tiers")
		}
	case "expression":
		charge.Formula, err = configString(raw["formula"], path+".formula")
	case "sum":
		inputs, parseErr := configArray(raw["components"], path+".components")
		if parseErr != nil {
			err = parseErr
			break
		}
		charge.Components = make([]Charge, 0, len(inputs))
		for index, input := range inputs {
			component, componentErr := parseCharge(input, fmt.Sprintf("%s.components[%d]", path, index), depth+1)
			if componentErr != nil {
				err = componentErr
				break
			}
			charge.Components = append(charge.Components, component)
		}
	default:
		return Charge{}, newConfigError(fmt.Sprintf("unsupported charge type '%s'", typeValue), nil)
	}
	if err != nil {
		return Charge{}, err
	}
	return charge, nil
}

func validatePricingCharge(charge Charge, definition OperationDefinition, operationKey string) error {
	// Check all measures before parsing expressions, including nested sums.
	var formulas []string
	var visit func(Charge) error
	visit = func(current Charge) error {
		if current.Measure != "" {
			if _, ok := definition.Measures[current.Measure]; !ok {
				return newConfigError(fmt.Sprintf("pricing for operation '%s' references undeclared measures %s", operationKey, current.Measure), nil)
			}
		}
		if current.Type == "expression" {
			formulas = append(formulas, current.Formula)
		}
		for _, component := range current.Components {
			if err := visit(component); err != nil {
				return err
			}
		}
		return nil
	}
	if err := visit(charge); err != nil || len(formulas) == 0 {
		return err
	}
	known := slices.AppendSeq(make([]string, 0, len(definition.Measures)), maps.Keys(definition.Measures))
	for _, formula := range formulas {
		if err := ValidateExpression(formula, known); err != nil {
			return err
		}
	}
	return nil
}

func parsePricing(value any) (*PricingConfig, error) {
	raw, err := configObject(value, "pricing")
	if err != nil {
		return nil, err
	}
	operationsRaw, err := configMap(raw, "operations", "pricing.operations")
	if err != nil {
		return nil, err
	}
	cardsRaw, err := configMap(raw, "rate_cards", "pricing.rate_cards")
	if err != nil {
		return nil, err
	}
	if err := validateConfigIdentifiers(operationsRaw, "pricing.operations"); err != nil {
		return nil, err
	}
	if err := validateConfigIdentifiers(cardsRaw, "pricing.rate_cards"); err != nil {
		return nil, err
	}
	if len(operationsRaw) == 0 || len(cardsRaw) == 0 {
		return nil, newConfigError("pricing.operations and pricing.rate_cards must not be empty", nil)
	}
	operations := make(map[string]OperationDefinition, len(operationsRaw))
	for _, operationKey := range sortedConfigKeys(operationsRaw) {
		path := "pricing.operations." + operationKey
		operationRaw, err := configObject(operationsRaw[operationKey], path)
		if err != nil {
			return nil, err
		}
		measuresRaw, err := configMap(operationRaw, "measures", path+".measures")
		if err != nil {
			return nil, err
		}
		dimensionsRaw, err := configMap(operationRaw, "dimensions", path+".dimensions")
		if err != nil {
			return nil, err
		}
		if err := validateConfigIdentifiers(measuresRaw, path+".measures"); err != nil {
			return nil, err
		}
		if err := validateConfigIdentifiers(dimensionsRaw, path+".dimensions"); err != nil {
			return nil, err
		}
		measures := make(map[string]MeasureDefinition, len(measuresRaw))
		for name, value := range measuresRaw {
			definition, err := configObject(value, path+".measures."+name)
			if err != nil {
				return nil, err
			}
			unit, err := configString(definition["unit"], path+".measures."+name+".unit")
			if err != nil {
				return nil, err
			}
			if err := validateConfigIdentifier(unit, path+".measures."+name+".unit"); err != nil {
				return nil, err
			}
			required := true
			if input, exists := definition["required"]; exists {
				required, err = configBool(input, path+".measures."+name+".required")
				if err != nil {
					return nil, err
				}
			}
			measures[name] = MeasureDefinition{Unit: unit, Required: required}
		}
		dimensions := make(map[string]DimensionDefinition, len(dimensionsRaw))
		for name, value := range dimensionsRaw {
			if _, overlaps := measures[name]; overlaps {
				return nil, newConfigError(fmt.Sprintf("operation '%s' reuses names as measures and dimensions", operationKey), nil)
			}
			definition, err := configObject(value, path+".dimensions."+name)
			if err != nil {
				return nil, err
			}
			typeValue, err := configString(definition["type"], path+".dimensions."+name+".type")
			if err != nil {
				return nil, err
			}
			required, err := configWithDefault(definition, path+".dimensions."+name, "required", true, configBool)
			if err != nil {
				return nil, err
			}
			dimensions[name] = DimensionDefinition{Type: typeValue, Required: required}
		}
		operations[operationKey] = OperationDefinition{Measures: measures, Dimensions: dimensions}
	}

	rateCards := make(map[string]RateCard, len(cardsRaw))
	for _, cardKey := range sortedConfigKeys(cardsRaw) {
		path := "pricing.rate_cards." + cardKey
		cardRaw, err := configObject(cardsRaw[cardKey], path)
		if err != nil {
			return nil, err
		}
		extends, err := configOptional(cardRaw, path, "extends", configString)
		if err != nil {
			return nil, err
		}
		operationPricesRaw, err := configMap(cardRaw, "operations", path+".operations")
		if err != nil {
			return nil, err
		}
		operationPrices := make(map[string]OperationPricing, len(operationPricesRaw))
		for operationKey, input := range operationPricesRaw {
			definition, exists := operations[operationKey]
			if !exists {
				return nil, newConfigError(fmt.Sprintf("rate card '%s' references unknown operation '%s'", cardKey, operationKey), nil)
			}
			operationPath := path + ".operations." + operationKey
			operationRaw, err := configObject(input, operationPath)
			if err != nil {
				return nil, err
			}
			rulesRaw, err := configWithDefault(operationRaw, operationPath, "rules", []any{}, configArray)
			if err != nil {
				return nil, err
			}
			rules := make([]PriceRule, 0, len(rulesRaw))
			for index, ruleInput := range rulesRaw {
				rulePath := fmt.Sprintf("%s.rules[%d]", operationPath, index)
				ruleRaw, err := configObject(ruleInput, rulePath)
				if err != nil {
					return nil, err
				}
				whenRaw, err := configObject(ruleRaw["when"], rulePath+".when")
				if err != nil {
					return nil, err
				}
				when := make(map[string]DimensionMatcher, len(whenRaw))
				for name, matcherInput := range whenRaw {
					dimension, exists := definition.Dimensions[name]
					if !exists {
						return nil, newConfigError(fmt.Sprintf("%s matches undeclared dimension '%s'", rulePath, name), nil)
					}
					matcher, err := parseDimensionMatcher(matcherInput, dimension, rulePath+".when."+name)
					if err != nil {
						return nil, err
					}
					when[name] = matcher
				}
				charge, err := parseCharge(ruleRaw["charge"], rulePath+".charge", 0)
				if err != nil {
					return nil, err
				}
				if err := validatePricingCharge(charge, definition, operationKey); err != nil {
					return nil, err
				}
				rules = append(rules, PriceRule{When: when, Charge: charge})
			}
			unmatchedRaw, err := configObject(operationRaw["unmatched"], operationPath+".unmatched")
			if err != nil {
				return nil, err
			}
			action, err := configString(unmatchedRaw["action"], operationPath+".unmatched.action")
			if err != nil {
				return nil, err
			}
			unmatched := UnmatchedPolicy{Action: action}
			if action == "charge" {
				charge, err := parseCharge(unmatchedRaw["charge"], operationPath+".unmatched.charge", 0)
				if err != nil {
					return nil, err
				}
				if err := validatePricingCharge(charge, definition, operationKey); err != nil {
					return nil, err
				}
				unmatched.Charge = &charge
			}
			operationPrices[operationKey] = OperationPricing{Rules: rules, Unmatched: unmatched}
		}
		rateCards[cardKey] = RateCard{Extends: extends, Operations: operationPrices}
	}
	pricing := &PricingConfig{Operations: operations, RateCards: rateCards}
	if err := validateRateCardInheritance(pricing); err != nil {
		return nil, err
	}
	return pricing, nil
}

func validateRateCardInheritance(pricing *PricingConfig) error {
	visiting := map[string]struct{}{}
	visited := map[string]struct{}{}
	var visit func(string) error
	visit = func(key string) error {
		if _, exists := visiting[key]; exists {
			return newConfigError(fmt.Sprintf("pricing rate-card inheritance cycle includes '%s'", key), nil)
		}
		if _, exists := visited[key]; exists {
			return nil
		}
		card, exists := pricing.RateCards[key]
		if !exists {
			return newConfigError(fmt.Sprintf("unknown rate card '%s'", key), nil)
		}
		visiting[key] = struct{}{}
		if card.Extends != nil {
			if err := visit(*card.Extends); err != nil {
				return err
			}
		}
		delete(visiting, key)
		visited[key] = struct{}{}
		return nil
	}
	for key := range pricing.RateCards {
		if err := visit(key); err != nil {
			return err
		}
	}
	return nil
}

// ResolvesOperation reports whether a rate card or one of its parents prices
// an operation. It is useful when validating plan authorization rules.
func ResolvesOperation(pricing *PricingConfig, cardKey, operation string) bool {
	if pricing == nil || cardKey == "" {
		return false
	}
	_, err := pricing.operationPricing(cardKey, operation)
	return err == nil
}

// Plan authorization and runtime pricing must use the same nearest ancestor.
func (pricing *PricingConfig) operationPricing(cardKey, operation string) (OperationPricing, error) {
	seen := map[string]struct{}{}
	for key := cardKey; ; {
		if _, exists := seen[key]; exists {
			return OperationPricing{}, newConfigError("pricing rate-card inheritance cycle detected", nil)
		}
		seen[key] = struct{}{}
		card, exists := pricing.RateCards[key]
		if !exists {
			return OperationPricing{}, newConfigError("unknown rate card '"+key+"'", nil)
		}
		if operationPricing, exists := card.Operations[operation]; exists {
			return operationPricing, nil
		}
		if card.Extends == nil {
			return OperationPricing{}, newConfigError(fmt.Sprintf("rate card '%s' has no price for operation '%s'", cardKey, operation), nil)
		}
		key = *card.Extends
	}
}
