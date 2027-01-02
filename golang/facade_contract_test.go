package bursar_test

import (
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"

	bursar "github.com/Zonastery/bursar/golang/v3"
	"github.com/Zonastery/bursar/golang/v3/storage/runtime"
)

func TestSharedFacadeContract(t *testing.T) {
	t.Parallel()
	data, err := os.ReadFile("internal/config/v3-facade-contract.json")
	if err != nil {
		t.Fatal(err)
	}
	var contract map[string][]string
	if err := json.Unmarshal(data, &contract); err != nil {
		t.Fatal(err)
	}
	surfaces := map[string]reflect.Type{
		"bursar":   reflect.TypeFor[*bursar.Bursar](),
		"catalog":  reflect.TypeFor[*bursar.CatalogService](),
		"accounts": reflect.TypeFor[*bursar.AccountService](),
		"credits":  reflect.TypeFor[*bursar.CreditsService](),
		"billing":  reflect.TypeFor[*bursar.BillingService](),
		"commerce": reflect.TypeFor[*bursar.CommerceService](),
		"runtime":  reflect.TypeFor[*runtime.Runtime](),
	}
	if len(contract) != len(surfaces) {
		t.Fatal("shared contract surfaces differ from Go")
	}
	for surface, sdk := range surfaces {
		if len(contract[surface]) == 0 {
			t.Fatalf("missing %s contract", surface)
		}
		for _, operation := range contract[surface] {
			name := goMethod(operation)
			if surface == "billing" && operation == "ingest_billing_event" {
				name = "Ingest"
			}
			if _, ok := sdk.MethodByName(name); !ok {
				t.Errorf("%s is missing %s", sdk, name)
			}
		}
	}
}

func goMethod(operation string) string {
	words := strings.Split(operation, "_")
	for i, word := range words {
		switch word {
		case "id":
			words[i] = "ID"
		case "ids":
			words[i] = "IDs"
		default:
			words[i] = strings.ToUpper(word[:1]) + word[1:]
		}
	}
	return strings.Join(words, "")
}
