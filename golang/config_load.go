package bursar

import (
	"bytes"
	_ "embed"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/dlclark/regexp2"
	"github.com/santhosh-tekuri/jsonschema/v6"
	"gopkg.in/yaml.v3"
)

// schemaRegexp adapts regexp2's ECMAScript-compatible engine to the schema
// validator. The canonical schema intentionally uses ECMA lookaheads, which
// Go's RE2 implementation does not support.
type schemaRegexp struct {
	source string
	value  *regexp2.Regexp
}

func (r schemaRegexp) String() string { return r.source }

func (r schemaRegexp) MatchString(value string) bool {
	matches, err := r.value.MatchString(value)
	return err == nil && matches
}

func compileSchemaRegexp(expression string) (jsonschema.Regexp, error) {
	compiled, err := regexp2.Compile(expression, regexp2.ECMAScript)
	if err != nil {
		return nil, err
	}
	return schemaRegexp{source: expression, value: compiled}, nil
}

const (
	configSchemaURL = "https://zonastery.github.io/bursar/pricing-config.schema.json"
	safeIntegerMax  = int64(9007199254740991)
)

//go:embed internal/config/pricing-config.schema.json
var pricingConfigSchemaJSON []byte

// LoadConfigFromMap validates and parses a raw snake_case configuration map.
func LoadConfigFromMap(data map[string]any) (*BursarConfig, error) {
	return LoadConfigFromMapWithEnvironment(data, "")
}

// LoadConfigFromMapWithEnvironment parses a catalog while retaining all provider bindings.
func LoadConfigFromMapWithEnvironment(data map[string]any, environment string) (*BursarConfig, error) {
	if data == nil {
		return nil, newConfigError("configuration must be an object", nil)
	}
	// Programmatic Go callers naturally construct []string and typed maps,
	// whereas JSON decoded input uses []any. Normalize those containers without
	// converting any number through float64 before schema validation.
	normalized := canonicalJSONMap(data)
	if err := validateConfigStructure(normalized); err != nil {
		return nil, err
	}
	if err := normalizeCatalog(normalized, environment); err != nil {
		return nil, err
	}
	return parseBursarConfig(normalized)
}

// LoadConfigJSON decodes JSON without converting numbers through float64,
// then validates and parses the configuration.
func LoadConfigJSON(data []byte) (*BursarConfig, error) {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	raw, err := decodeJSONValue(decoder)
	if err != nil {
		return nil, newConfigError("invalid JSON configuration", err)
	}
	if _, err := decoder.Token(); err != io.EOF {
		if err == nil {
			return nil, newConfigError("invalid JSON configuration: trailing content", nil)
		}
		return nil, newConfigError("invalid JSON configuration", err)
	}
	object, ok := raw.(map[string]any)
	if !ok {
		return nil, newConfigError("configuration must be an object", nil)
	}
	return LoadConfigFromMap(object)
}

// decodeJSONValue recursively decodes an arbitrary JSON value while rejecting
// duplicate object keys. encoding/json otherwise follows JavaScript's
// last-key-wins behavior, which is unsafe for financial configuration because
// a duplicate can silently replace a reviewed value.
func decodeJSONValue(decoder *json.Decoder) (any, error) {
	token, err := decoder.Token()
	if err != nil {
		return nil, err
	}
	delimiter, isDelimiter := token.(json.Delim)
	if !isDelimiter {
		return token, nil
	}
	switch delimiter {
	case '{':
		result := map[string]any{}
		for decoder.More() {
			keyToken, err := decoder.Token()
			if err != nil {
				return nil, err
			}
			key, ok := keyToken.(string)
			if !ok {
				return nil, fmt.Errorf("JSON object key is not a string")
			}
			if _, exists := result[key]; exists {
				return nil, fmt.Errorf("duplicate JSON key %q", key)
			}
			value, err := decodeJSONValue(decoder)
			if err != nil {
				return nil, err
			}
			result[key] = value
		}
		end, err := decoder.Token()
		if err != nil {
			return nil, err
		}
		if end != json.Delim('}') {
			return nil, fmt.Errorf("expected JSON object terminator")
		}
		return result, nil
	case '[':
		result := []any{}
		for decoder.More() {
			value, err := decodeJSONValue(decoder)
			if err != nil {
				return nil, err
			}
			result = append(result, value)
		}
		end, err := decoder.Token()
		if err != nil {
			return nil, err
		}
		if end != json.Delim(']') {
			return nil, fmt.Errorf("expected JSON array terminator")
		}
		return result, nil
	default:
		return nil, fmt.Errorf("unexpected JSON delimiter %q", delimiter)
	}
}

// LoadConfigYAML decodes a YAML mapping and rejects aliases, non-string keys,
// and duplicate mapping keys before applying the same schema and semantics as
// JSON input.
func LoadConfigYAML(data []byte) (*BursarConfig, error) {
	// Version directives only occur in the header before document content.
	for _, line := range strings.Split(strings.TrimPrefix(string(data), "\ufeff"), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "#") {
			continue
		}
		if strings.HasPrefix(line, "%YAML") && (len(line) == 5 || strings.ContainsAny(line[5:6], " \t\r")) {
			return nil, newConfigError("YAML version directives are not supported", nil)
		}
		if !strings.HasPrefix(line, "%") {
			break
		}
	}
	var node yaml.Node
	decoder := yaml.NewDecoder(bytes.NewReader(data))
	if err := decoder.Decode(&node); err != nil {
		return nil, newConfigError("invalid YAML configuration", err)
	}
	var extra yaml.Node
	if err := decoder.Decode(&extra); err != io.EOF {
		return nil, newConfigError("configuration must contain a single YAML document", err)
	}
	normalizeYAMLScalars(&node)
	if err := validateYAMLNode(&node); err != nil {
		return nil, err
	}
	var raw any
	if err := node.Decode(&raw); err != nil {
		return nil, newConfigError("invalid YAML configuration", err)
	}
	object, ok := normalizeYAMLValue(raw).(map[string]any)
	if !ok {
		return nil, newConfigError("configuration must be an object", nil)
	}
	return LoadConfigFromMap(object)
}

// LoadConfigFile loads a .json, .yaml, or .yml catalog file. It intentionally
// contains no command-line behavior, so applications remain free to compose it
// with their own configuration systems.
func LoadConfigFile(filename string) (*BursarConfig, error) {
	contents, err := os.ReadFile(filename)
	if err != nil {
		return nil, newConfigError("unable to read configuration file", err)
	}
	switch strings.ToLower(filepath.Ext(filename)) {
	case ".json":
		return LoadConfigJSON(contents)
	case ".yaml", ".yml":
		return LoadConfigYAML(contents)
	default:
		return nil, newConfigError("configuration file must end in .json, .yaml, or .yml", nil)
	}
}

var configSchema = sync.OnceValues(func() (*jsonschema.Schema, error) {
	decoder := json.NewDecoder(bytes.NewReader(pricingConfigSchemaJSON))
	decoder.UseNumber()
	var schemaDocument any
	if err := decoder.Decode(&schemaDocument); err != nil {
		return nil, fmt.Errorf("decode embedded pricing config schema: %w", err)
	}
	compiler := jsonschema.NewCompiler()
	compiler.UseRegexpEngine(compileSchemaRegexp)
	compiler.AssertFormat()
	if err := compiler.AddResource(configSchemaURL, schemaDocument); err != nil {
		return nil, fmt.Errorf("register embedded pricing config schema: %w", err)
	}
	return compiler.Compile(configSchemaURL)
})

func validateConfigStructure(data map[string]any) error {
	schema, err := configSchema()
	if err != nil {
		return newConfigError("embedded pricing config schema is invalid", err)
	}
	if err := schema.Validate(data); err != nil {
		return newConfigError("configuration does not match the Bursar schema", err)
	}
	return nil
}

// yaml.v3 resolves timestamps and legacy leading-zero octal using YAML 1.1
// rules. Normalize implicit scalars to YAML 1.2 core before validation.
func normalizeYAMLScalars(node *yaml.Node) {
	if node.Kind == yaml.ScalarNode {
		if node.Tag == "!!timestamp" && node.Style&yaml.TaggedStyle == 0 {
			node.Tag = "!!str"
		} else if node.Tag == "!!int" {
			value := node.Value
			sign := ""
			if strings.HasPrefix(value, "+") || strings.HasPrefix(value, "-") {
				sign, value = value[:1], value[1:]
			}
			if len(value) > 1 && value[0] == '0' && value[1] >= '0' && value[1] <= '9' {
				value = strings.TrimLeft(value, "0")
				if value == "" {
					value = "0"
				}
				node.Value = sign + value
			}
		}
	}
	for _, child := range node.Content {
		normalizeYAMLScalars(child)
	}
}

func validateYAMLNode(node *yaml.Node) error {
	if node == nil {
		return newConfigError("configuration must be an object", nil)
	}
	switch node.Kind {
	case yaml.DocumentNode, yaml.SequenceNode:
		for _, child := range node.Content {
			if err := validateYAMLNode(child); err != nil {
				return err
			}
		}
	case yaml.ScalarNode:
		switch node.Tag {
		case "!!str", "!!null", "!!bool", "!!int":
		case "!!float":
			lower := strings.ToLower(node.Value)
			if strings.Contains(lower, ".inf") || strings.Contains(lower, ".nan") {
				return newConfigError("YAML configuration must contain JSON values", nil)
			}
		default:
			return newConfigError("YAML configuration must contain JSON values", nil)
		}
	case yaml.AliasNode:
		return newConfigError("YAML aliases are not supported in configuration", nil)
	case yaml.MappingNode:
		keys := make(map[string]struct{}, len(node.Content)/2)
		for index := 0; index+1 < len(node.Content); index += 2 {
			key := node.Content[index]
			if key.Kind != yaml.ScalarNode || key.Tag != "!!str" {
				return newConfigError("YAML configuration keys must be strings", nil)
			}
			if _, exists := keys[key.Value]; exists {
				return newConfigError(fmt.Sprintf("YAML configuration contains duplicate key %q", key.Value), nil)
			}
			keys[key.Value] = struct{}{}
			if err := validateYAMLNode(node.Content[index+1]); err != nil {
				return err
			}
		}
	}
	return nil
}

func normalizeYAMLValue(value any) any {
	switch typed := value.(type) {
	case time.Time:
		// yaml.v3 resolves unquoted RFC 3339 timestamps to time.Time. The
		// canonical JSON schema expects date-time strings, so preserve the
		// instant without forcing callers to quote otherwise valid YAML.
		return typed.Format(time.RFC3339Nano)
	case map[string]any:
		result := make(map[string]any, len(typed))
		for key, child := range typed {
			result[key] = normalizeYAMLValue(child)
		}
		return result
	case map[any]any:
		result := make(map[string]any, len(typed))
		for key, child := range typed {
			stringKey, ok := key.(string)
			if !ok {
				return value
			}
			result[stringKey] = normalizeYAMLValue(child)
		}
		return result
	case []any:
		result := make([]any, len(typed))
		for index, child := range typed {
			result[index] = normalizeYAMLValue(child)
		}
		return result
	default:
		return value
	}
}

func parseBursarConfig(raw map[string]any) (*BursarConfig, error) {
	version, err := configInteger(raw["version"], "version")
	if err != nil {
		return nil, err
	}
	if version != 1 {
		return nil, newConfigError("version must equal 1", nil)
	}

	catalogRaw, err := configMap(raw, "catalog", "catalog")
	if err != nil {
		return nil, err
	}
	defaultPlan, err := configOptional(catalogRaw, "catalog", "default_plan", configString)
	if err != nil {
		return nil, err
	}

	subscriptionEndPlan, err := configOptional(catalogRaw, "catalog", "subscription_end_plan", configString)
	if err != nil {
		return nil, err
	}

	credits, err := parseCredits(raw["credits"])
	if err != nil {
		return nil, err
	}
	entitlements, err := parseEntitlements(raw["entitlements"])
	if err != nil {
		return nil, err
	}
	admission, err := parseAdmission(raw["admission"])
	if err != nil {
		return nil, err
	}
	var pricing *PricingConfig
	if input, ok := raw["pricing"]; ok && input != nil {
		pricing, err = parsePricing(input)
		if err != nil {
			return nil, err
		}
	}
	for policyKey, policy := range admission.Policies {
		for operation, feature := range policy.DeferredSettlement {
			if pricing == nil {
				return nil, newConfigError(fmt.Sprintf("admission policy %q references unknown operation %s", policyKey, operation), nil)
			}
			if _, exists := pricing.Operations[operation]; !exists {
				return nil, newConfigError(fmt.Sprintf("admission policy %q references unknown operation %s", policyKey, operation), nil)
			}
			if definition, exists := entitlements.Features[feature]; !exists || definition.Type != "boolean" {
				return nil, newConfigError(fmt.Sprintf("admission policy %q references unknown or non-boolean feature %s", policyKey, feature), nil)
			}
		}
		for operation := range policy.Operations {
			if pricing == nil {
				return nil, newConfigError(fmt.Sprintf("admission policy '%s' references unknown operation %s", policyKey, operation), nil)
			}
			if _, exists := pricing.Operations[operation]; !exists {
				return nil, newConfigError(fmt.Sprintf("admission policy '%s' references unknown operation %s", policyKey, operation), nil)
			}
		}
	}
	commerce, err := parseCommerce(raw["commerce"], credits)
	if err != nil {
		return nil, err
	}
	plans, err := parsePlans(raw["plans"], pricing, credits, entitlements, admission, commerce)
	if err != nil {
		return nil, err
	}
	for offerKey, offer := range commerce.Offers {
		if offer.Type == "subscription" && (offer.Plan == nil || plans[*offer.Plan].DisplayName == "") {
			return nil, newConfigError(fmt.Sprintf("commerce.offers.%s.plan references unknown plan", offerKey), nil)
		}
	}
	for programKey, program := range credits.GrantPrograms {
		for _, plan := range program.EligibilityPlans {
			if _, exists := plans[plan]; !exists {
				return nil, newConfigError(fmt.Sprintf("grant program '%s' references unknown plans %s", programKey, plan), nil)
			}
		}
	}
	if defaultPlan != nil {
		if _, exists := plans[*defaultPlan]; !exists {
			return nil, newConfigError("catalog.default_plan references unknown plan '"+*defaultPlan+"'", nil)
		}
	}
	if subscriptionEndPlan != nil {
		if _, exists := plans[*subscriptionEndPlan]; !exists {
			return nil, newConfigError("catalog.subscription_end_plan references unknown plan", nil)
		}
	}
	if len(plans) > 0 && defaultPlan == nil {
		return nil, newConfigError("catalog.default_plan is required when plans are configured", nil)
	}
	return &BursarConfig{
		Version:      1,
		Catalog:      CatalogConfig{DefaultPlan: defaultPlan, SubscriptionEndPlan: subscriptionEndPlan},
		Pricing:      pricing,
		Credits:      credits,
		Entitlements: entitlements,
		Admission:    admission,
		Plans:        plans,
		Commerce:     commerce,
	}, nil
}
