package bursar

import (
	"bytes"
	"encoding/json"
	"os"
	"testing"
)

// Cases without version metadata apply to both SDK generations. The v3-only
// fixture contains historical shapes whose v4 equivalents have changed.
func TestConfigValidationParityFixture(t *testing.T) {
	runConfigValidationFixture(t, "../tests/parity/config_validation_cases.json", true)
	runConfigValidationFixture(t, "internal/config/v3-config-validation-cases.json", false)
}

func runConfigValidationFixture(t *testing.T, path string, shared bool) {
	t.Helper()
	contents, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read validation fixture: %v", err)
	}
	var fixture struct {
		Cases []struct {
			Name     string          `json:"name"`
			Expect   string          `json:"expect"`
			Config   json.RawMessage `json:"config"`
			Versions json.RawMessage `json:"versions"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(contents, &fixture); err != nil {
		t.Fatalf("decode fixture: %v", err)
	}
	if len(fixture.Cases) == 0 {
		t.Fatal("empty validation fixture")
	}
	seen := make(map[string]bool)
	for _, testCase := range fixture.Cases {
		if testCase.Name == "" || seen[testCase.Name] || (testCase.Expect != "accept" && testCase.Expect != "reject") || len(testCase.Config) == 0 {
			t.Fatalf("invalid case %q", testCase.Name)
		}
		seen[testCase.Name] = true
		if len(testCase.Versions) != 0 {
			if !shared {
				t.Fatalf("v3 fixture case %q must not declare versions", testCase.Name)
			}
			var versions []string
			if err := json.Unmarshal(testCase.Versions, &versions); err != nil || len(versions) == 0 {
				t.Fatalf("invalid versions for %q", testCase.Name)
			}
			includesV3 := false
			seenVersions := make(map[string]bool)
			for _, version := range versions {
				if (version != "v3" && version != "v4") || seenVersions[version] {
					t.Fatalf("invalid version %q for %q", version, testCase.Name)
				}
				seenVersions[version] = true
				includesV3 = includesV3 || version == "v3"
			}
			if !includesV3 {
				continue
			}
		}
		t.Run(testCase.Name, func(t *testing.T) {
			decoder := json.NewDecoder(bytes.NewReader(testCase.Config))
			decoder.UseNumber()
			var raw map[string]any
			if err := decoder.Decode(&raw); err != nil {
				t.Fatalf("decode config: %v", err)
			}
			parsed, err := LoadConfigFromMap(raw)
			if testCase.Expect == "accept" && err != nil {
				t.Fatalf("config rejected: %v", err)
			}
			if testCase.Expect == "accept" {
				canonical := CanonicalParsedBursarConfigDict(parsed)
				if _, err := LoadConfigFromMap(canonical); err != nil {
					if typed, ok := AsBursarError(err); ok && typed.Unwrap() != nil {
						t.Fatalf("canonical config rejected: %v: %v", err, typed.Unwrap())
					}
					t.Fatalf("canonical config rejected: %v", err)
				}
			}
			if testCase.Expect == "reject" && err == nil {
				t.Fatal("config accepted; expected rejection")
			}
		})
	}
}

func TestConfigYAMLUsesSameValidationBoundary(t *testing.T) {
	config, err := LoadConfigYAML([]byte("version: 1\ncredits: {}\n"))
	if err != nil {
		t.Fatalf("valid YAML config rejected: %v", err)
	}
	if config.Version != 1 {
		t.Fatalf("version = %d, want 1", config.Version)
	}
	if _, err := LoadConfigYAML([]byte("version: 1\nversion: 1\ncredits: {}\n")); err == nil {
		t.Fatal("duplicate YAML keys accepted")
	}
	if _, err := LoadConfigYAML([]byte("version: 1\ncredits:\n  display:\n    currency: USD\n    units_per_major: 1.5\n")); err == nil {
		t.Fatal("numeric YAML decimal accepted")
	}
	if _, err := LoadConfigJSON([]byte(`{"version":1,"credits":{},"credits":{}}`)); err == nil {
		t.Fatal("duplicate JSON keys accepted")
	}
	if _, err := LoadConfigJSON([]byte(`{"version":1,"credits":{"buckets":{},"buckets":{}}}`)); err == nil {
		t.Fatal("nested duplicate JSON keys accepted")
	}
}

func TestCatalogRolloutValidation(t *testing.T) {
	rollout, err := LoadCatalogRollout(map[string]any{
		"plans": map[string]any{
			"pro": map[string]any{"effective": "immediate", "include_pinned": true},
		},
	})
	if err != nil {
		t.Fatalf("load rollout: %v", err)
	}
	if !rollout.Plans["pro"].IncludePinned {
		t.Fatal("include_pinned was not retained")
	}
	if _, err := LoadCatalogRollout(map[string]any{
		"plans": map[string]any{
			"pro": map[string]any{"effective": "immediate", "include_pinned": true, "includePinned": false},
		},
	}); err == nil {
		t.Fatal("ambiguous rollout aliases accepted")
	}
}

func TestConfigAcceptsTypedGoContainersWithoutFloatCoercion(t *testing.T) {
	config, err := LoadConfigFromMap(map[string]any{
		"version": 1,
		"credits": map[string]any{},
		"catalog": map[string]any{"default_plan": "free"},
		"plans": map[string]any{
			"free": map[string]any{
				"display_name":       "Free",
				"allowed_operations": "none",
			},
		},
	})
	if err != nil {
		t.Fatalf("typed Go config rejected: %v", err)
	}
	if config.Plans["free"].DisplayName != "Free" {
		t.Fatalf("parsed plan = %#v", config.Plans["free"])
	}
}

func TestSignupGrantMustBeOncePerSubject(t *testing.T) {
	for _, tc := range []struct {
		trigger, scope string
		maximum        int
		valid          bool
	}{
		{"account_created", "subject", 1, true},
		{"account_created", "event", 1, false},
		{"account_created", "subject", 2, false},
		{"referral_completed", "event", 2, true},
	} {
		config := map[string]any{"version": 1, "credits": map[string]any{
			"buckets":        map[string]any{"default": map[string]any{"priority": 1}},
			"default_bucket": "default",
			"grant_programs": map[string]any{"signup": map[string]any{
				"trigger": tc.trigger, "idempotency_scope": tc.scope, "max_awards_per_subject": tc.maximum,
				"awards": []any{map[string]any{"amount": "5", "bucket": "default"}},
			}},
		}}
		_, err := LoadConfigFromMap(config)
		if (err == nil) != tc.valid {
			t.Errorf("%s/%s/%d: error = %v", tc.trigger, tc.scope, tc.maximum, err)
		}
	}
}

// The v3 schema also describes deferred settlement, added after its last tag.
func TestV3DeferredSettlementConfig(t *testing.T) {
	contents, err := os.ReadFile("internal/config/v3-config-validation-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Name   string          `json:"name"`
			Config json.RawMessage `json:"config"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(contents, &fixture); err != nil {
		t.Fatal(err)
	}
	var source json.RawMessage
	for _, c := range fixture.Cases {
		if c.Name == "typed_catalog_accepted" {
			source = c.Config
		}
	}
	if source == nil {
		t.Fatal("missing typed catalog fixture")
	}
	for _, tc := range []struct {
		name    string
		mapping any
		valid   bool
	}{
		{"valid", map[string]any{"completion": "tutor_chat"}, true},
		{"unknown operation", map[string]any{"missing": "tutor_chat"}, false},
		{"unknown feature", map[string]any{"completion": "missing"}, false},
		{"invalid type", map[string]any{"completion": true}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var raw map[string]any
			if err := json.Unmarshal(source, &raw); err != nil {
				t.Fatal(err)
			}
			raw["admission"] = map[string]any{"policies": map[string]any{"standard": map[string]any{"deferred_settlement": tc.mapping}}}
			parsed, err := LoadConfigFromMap(raw)
			if (err == nil) != tc.valid {
				t.Fatalf("load error = %v, valid = %t", err, tc.valid)
			}
			if tc.valid {
				if got := parsed.Admission.Policies["standard"].DeferredSettlement["completion"]; got != "tutor_chat" {
					t.Fatalf("deferred feature = %q", got)
				}
				if _, err := LoadConfigFromMap(CanonicalParsedBursarConfigDict(parsed)); err != nil {
					t.Fatalf("round trip: %v", err)
				}
			}
		})
	}
}
