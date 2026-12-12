package bursar

import (
	"encoding/json"
	"fmt"
	"maps"
	"math"
	"regexp"
	"slices"
	"time"

	"github.com/shopspring/decimal"
)

func configObject(value any, path string) (map[string]any, error) {
	object, ok := value.(map[string]any)
	if !ok {
		return nil, newConfigError(path+" must be an object", nil)
	}
	return object, nil
}

func configArray(value any, path string) ([]any, error) {
	array, ok := value.([]any)
	if !ok {
		return nil, newConfigError(path+" must be an array", nil)
	}
	return array, nil
}

func configString(value any, path string) (string, error) {
	stringValue, ok := value.(string)
	if !ok {
		return "", newConfigError(path+" must be a string", nil)
	}
	return stringValue, nil
}

func configBool(value any, path string) (bool, error) {
	boolValue, ok := value.(bool)
	if !ok {
		return false, newConfigError(path+" must be boolean", nil)
	}
	return boolValue, nil
}

func configInteger(value any, path string) (int, error) {
	parsed, err := configInt64(value, path)
	if err != nil {
		return 0, err
	}
	if int64(int(parsed)) != parsed {
		return 0, newConfigError(path+" is outside the platform integer range", nil)
	}
	return int(parsed), nil
}

func configInt64(value any, path string) (int64, error) {
	var parsed int64
	switch number := value.(type) {
	case json.Number:
		var err error
		parsed, err = number.Int64()
		if err != nil {
			return 0, newConfigError(path+" must be an integer", err)
		}
	case int:
		parsed = int64(number)
	case int8:
		parsed = int64(number)
	case int16:
		parsed = int64(number)
	case int32:
		parsed = int64(number)
	case int64:
		parsed = number
	case uint:
		if uint64(number) > uint64(math.MaxInt64) {
			return 0, newConfigError(path+" is outside the platform integer range", nil)
		}
		parsed = int64(number)
	case uint8:
		parsed = int64(number)
	case uint16:
		parsed = int64(number)
	case uint32:
		parsed = int64(number)
	case uint64:
		if number > uint64(math.MaxInt64) {
			return 0, newConfigError(path+" is outside the platform integer range", nil)
		}
		parsed = int64(number)
	case float64:
		if math.IsNaN(number) || math.IsInf(number, 0) || math.Trunc(number) != number {
			return 0, newConfigError(path+" must be an integer", nil)
		}
		if number > float64(safeIntegerMax) || number < -float64(safeIntegerMax) {
			return 0, newConfigError(path+" is outside the safe integer range", nil)
		}
		parsed = int64(number)
	default:
		return 0, newConfigError(path+" must be an integer", nil)
	}
	if parsed > safeIntegerMax || parsed < -safeIntegerMax {
		return 0, newConfigError(path+" is outside the safe integer range", nil)
	}
	return parsed, nil
}

func configDecimal(value any, path string) (Amount, error) {
	stringValue, ok := value.(string)
	if !ok {
		return decimal.Zero, newConfigError(path+" must be a decimal string", nil)
	}
	parsed, err := NewAmount(stringValue)
	if err != nil {
		return decimal.Zero, newConfigError(path+" must be a valid decimal string", err)
	}
	return parsed, nil
}

var configIdentifierPattern = regexp.MustCompile(`^[a-z][a-z0-9_]*$`)
var configRegionPattern = regexp.MustCompile(`^[A-Z]{2}(?:-[A-Z0-9]{1,3})?$`)

func validateConfigIdentifier(value, path string) error {
	if !configIdentifierPattern.MatchString(value) {
		return newConfigError(path+" must be a non-empty snake_case identifier", nil)
	}
	return nil
}

func validateConfigIdentifiers(values map[string]any, path string) error {
	for key := range values {
		if err := validateConfigIdentifier(key, path+"."+key); err != nil {
			return err
		}
	}
	return nil
}

func sortedConfigKeys(values map[string]any) []string {
	keys := slices.AppendSeq(make([]string, 0, len(values)), maps.Keys(values))
	slices.Sort(keys)
	return keys
}

// Apply defaults only to omitted or null fields. Explicit zeroes and false
// must still pass through the field parser.
func configWithDefault[T any](raw map[string]any, path, key string, fallback T, parse func(any, string) (T, error)) (T, error) {
	value := raw[key]
	if value == nil {
		return fallback, nil
	}
	return parse(value, path+"."+key)
}

func configOptional[T any](raw map[string]any, path, key string, parse func(any, string) (T, error)) (*T, error) {
	value := raw[key]
	if value == nil {
		return nil, nil
	}
	parsed, err := parse(value, path+"."+key)
	if err != nil {
		return nil, err
	}
	return &parsed, nil
}

func configMap(raw map[string]any, key, path string) (map[string]any, error) {
	value, ok := raw[key]
	if !ok || value == nil {
		return map[string]any{}, nil
	}
	return configObject(value, path)
}

func configSliceStrings(value any, path string) ([]string, error) {
	items, err := configArray(value, path)
	if err != nil {
		return nil, err
	}
	result := make([]string, len(items))
	for index, item := range items {
		parsed, err := configString(item, fmt.Sprintf("%s[%d]", path, index))
		if err != nil {
			return nil, err
		}
		result[index] = parsed
	}
	return result, nil
}

func parseDuration(value any, path string) (Duration, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return Duration{}, err
	}
	unit, err := configString(raw["unit"], path+".unit")
	if err != nil {
		return Duration{}, err
	}
	count, err := configInteger(raw["count"], path+".count")
	if err != nil {
		return Duration{}, err
	}
	return Duration{Unit: unit, Count: count}, nil
}

func parseBillingInterval(value any, path string) (BillingInterval, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return BillingInterval{}, err
	}
	unit, err := configString(raw["unit"], path+".unit")
	if err != nil {
		return BillingInterval{}, err
	}
	count, err := configWithDefault(raw, path, "count", 1, configInteger)
	if err != nil {
		return BillingInterval{}, err
	}
	return BillingInterval{Unit: unit, Count: count}, nil
}

func parseTimezone(value any, path string) (string, error) {
	zone, err := configString(value, path)
	if err != nil {
		return "", err
	}
	if zone == "" || zone == "Local" {
		return "", newConfigError(path+" must be a valid IANA timezone", nil)
	}
	if _, err := time.LoadLocation(zone); err != nil {
		return "", newConfigError(path+" must be a valid IANA timezone", err)
	}
	return zone, nil
}

func parseWindow(value any, path string) (Window, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return Window{}, err
	}
	typeValue, err := configString(raw["type"], path+".type")
	if err != nil {
		return Window{}, err
	}
	switch typeValue {
	case "rolling":
		duration, err := parseDuration(raw["duration"], path+".duration")
		if err != nil {
			return Window{}, err
		}
		return Window{Type: "rolling", Duration: &duration}, nil
	case "plan_assignment":
		interval, err := parseBillingInterval(raw["interval"], path+".interval")
		if err != nil {
			return Window{}, err
		}
		timezone, err := configWithDefault(raw, path, "timezone", "UTC", parseTimezone)
		if err != nil {
			return Window{}, newConfigError(path+".timezone must be a valid IANA timezone", err)
		}
		return Window{Type: "plan_assignment", Interval: &interval, Timezone: timezone}, nil
	case "calendar":
		unit, err := configString(raw["unit"], path+".unit")
		if err != nil {
			return Window{}, err
		}
		count, err := configWithDefault(raw, path, "count", 1, configInteger)
		if err != nil {
			return Window{}, err
		}
		timezone, err := configWithDefault(raw, path, "timezone", "UTC", parseTimezone)
		if err != nil {
			return Window{}, err
		}
		return Window{Type: "calendar", Unit: unit, Count: count, Timezone: timezone}, nil
	default:
		return Window{}, newConfigError(path+".type must be calendar, rolling, or plan_assignment", nil)
	}
}

func parseRegions(raw map[string]any, path string) ([]string, error) {
	regions, err := configWithDefault(raw, path, "regions", []string{}, configSliceStrings)
	if err != nil {
		return nil, err
	}
	seen := make(map[string]struct{}, len(regions))
	for _, region := range regions {
		if !configRegionPattern.MatchString(region) {
			return nil, newConfigError(path+".regions must contain uppercase ISO-style region codes", nil)
		}
		if _, exists := seen[region]; exists {
			return nil, newConfigError(path+".regions must not contain duplicates", nil)
		}
		seen[region] = struct{}{}
	}
	return regions, nil
}

func parseAvailability(value any, path string) (Availability, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return Availability{}, err
	}
	startsAt, err := configOptional(raw, path, "starts_at", configString)
	if err != nil {
		return Availability{}, err
	}
	endsAt, err := configOptional(raw, path, "ends_at", configString)
	if err != nil {
		return Availability{}, err
	}
	regions, err := parseRegions(raw, path)
	if err != nil {
		return Availability{}, err
	}
	if startsAt != nil && endsAt != nil {
		start, startErr := time.Parse(time.RFC3339, *startsAt)
		end, endErr := time.Parse(time.RFC3339, *endsAt)
		if startErr == nil && endErr == nil && !end.After(start) {
			return Availability{}, newConfigError(path+".ends_at must be later than starts_at", nil)
		}
	}
	return Availability{StartsAt: startsAt, EndsAt: endsAt, Regions: regions}, nil
}

func parseExpiry(value any, path string) (ExpiryPolicy, error) {
	raw, err := configObject(value, path)
	if err != nil {
		return ExpiryPolicy{}, err
	}
	typeValue, err := configString(raw["type"], path+".type")
	if err != nil {
		return ExpiryPolicy{}, err
	}
	switch typeValue {
	case "never", "subscription_end":
		return ExpiryPolicy{Type: typeValue}, nil
	case "after_grant":
		interval, err := parseBillingInterval(raw["interval"], path+".interval")
		if err != nil {
			return ExpiryPolicy{}, err
		}
		timezone, err := configWithDefault(raw, path, "timezone", "UTC", parseTimezone)
		if err != nil {
			return ExpiryPolicy{}, err
		}
		return ExpiryPolicy{Type: typeValue, Interval: &interval, Timezone: timezone}, nil
	case "end_of_window":
		window, err := parseWindow(raw["window"], path+".window")
		if err != nil {
			return ExpiryPolicy{}, err
		}
		if window.Type == "rolling" {
			return ExpiryPolicy{}, newConfigError(path+" cannot use a rolling window", nil)
		}
		return ExpiryPolicy{Type: typeValue, Window: &window}, nil
	case "fixed_at":
		at, err := configString(raw["at"], path+".at")
		if err != nil {
			return ExpiryPolicy{}, err
		}
		return ExpiryPolicy{Type: typeValue, At: &at}, nil
	default:
		return ExpiryPolicy{}, newConfigError(path+".type is invalid", nil)
	}
}
