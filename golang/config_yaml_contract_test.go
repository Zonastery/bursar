package bursar

import (
	"encoding/json"
	"os"
	"testing"
)

func TestSharedYAMLCoreContract(t *testing.T) {
	data, err := os.ReadFile("../common/testdata/yaml-core.yaml")
	if err != nil {
		t.Fatal(err)
	}
	config, err := LoadConfigYAML(data)
	if err != nil {
		t.Fatal(err)
	}
	if *config.Catalog.DefaultPlan != "on" || config.Plans["on"].DisplayName != "2025-01-01" || config.Plans["on"].Rank != 12 {
		t.Fatalf("unexpected config: %#v", config)
	}
	for _, suffix := range []string{"\n---\nversion: 1\n", "\nx: &a value\ny: *a\n", "\n1: value\n", "\nversion: 1\n"} {
		if _, err := LoadConfigYAML(append(append([]byte{}, data...), []byte(suffix)...)); err == nil {
			t.Errorf("accepted invalid YAML %q", suffix)
		}
	}
}

func TestSharedYAMLFileCases(t *testing.T) {
	raw, err := os.ReadFile("../common/testdata/config-file-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name, Content, Amount, Format, Field string
		Versions                             []string
		Accepted                             bool
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		if tc.Versions != nil {
			if len(tc.Versions) != 1 || tc.Versions[0] != "v4" {
				t.Fatalf("invalid versions for %q", tc.Name)
			}
			continue
		}
		t.Run(tc.Name, func(t *testing.T) {
			var config *BursarConfig
			var err error
			if tc.Format == "json" {
				config, err = LoadConfigJSON([]byte(tc.Content))
			} else {
				config, err = LoadConfigYAML([]byte(tc.Content))
			}
			if !tc.Accepted {
				if err == nil {
					t.Fatal("expected rejection")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			charge := config.Pricing.RateCards["standard"].Operations["export_report"].Unmatched.Charge
			value := charge.Amount.String()
			if tc.Field == "rate" {
				value = charge.Rate.String()
			}
			if value != tc.Amount || config.Plans["on"].Rank != 12 {
				t.Fatalf("unexpected charge or rank: %#v", charge)
			}
		})
	}
}
