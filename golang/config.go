package bursar

import "maps"

// BursarConfig is the validated, normalized representation of a Bursar
// pricing catalog.  Its fields intentionally use Go naming while input and
// canonical serialization use the stable snake_case configuration contract.
type BursarConfig struct {
	Version      int
	Catalog      CatalogConfig
	Pricing      *PricingConfig
	Credits      CreditsConfig
	Entitlements EntitlementsConfig
	Admission    AdmissionConfig
	Plans        map[string]PlanDefinition
	Commerce     CommerceConfig
}

// ParsedBursarConfig is retained as an explicit name for parity with the
// JavaScript and Python SDK documentation.
type ParsedBursarConfig = BursarConfig

type CatalogConfig struct {
	DefaultPlan         *string
	SubscriptionEndPlan *string
}

type Duration struct {
	Unit  string
	Count int
}

type BillingInterval struct {
	Unit  string `json:"unit"`
	Count int    `json:"count"`
}

// Window is one of calendar, rolling, or plan_assignment.  Calendar fields
// use Unit/Count/Timezone, rolling uses Duration, and plan_assignment uses
// Interval/Timezone.
type Window struct {
	Type     string
	Unit     string
	Count    int
	Timezone string
	Duration *Duration
	Interval *BillingInterval
}

type Availability struct {
	StartsAt *string
	EndsAt   *string
	Regions  []string
}

type ExpiryPolicy struct {
	Type     string
	Interval *BillingInterval
	Timezone string
	Window   *Window
	At       *string
}

type MeasureDefinition struct {
	Unit     string
	Required bool
}

type DimensionDefinition struct {
	Type     string
	Required bool
}

// MatcherScalar is restricted to the three configuration dimension kinds.
type MatcherScalar = any

type DimensionMatcher struct {
	Op     string
	Value  MatcherScalar
	Values []MatcherScalar
	GT     *Amount
	GTE    *Amount
	LT     *Amount
	LTE    *Amount
}

type GraduatedTier struct {
	UpTo *Amount
	Rate Amount
}

// Charge represents every supported pricing charge.  The Type field selects
// the relevant fields: flat, per_unit, package, graduated, volume,
// expression, or sum.
type Charge struct {
	Type       string
	Amount     Amount
	Measure    string
	Rate       Amount
	UnitSize   Amount
	Units      Amount
	Rounding   string
	Tiers      []GraduatedTier
	Formula    string
	Components []Charge
}

type PriceRule struct {
	When   map[string]DimensionMatcher
	Charge Charge
}

type UnmatchedPolicy struct {
	Action string
	Charge *Charge
}

type OperationPricing struct {
	Rules     []PriceRule
	Unmatched UnmatchedPolicy
}

type OperationDefinition struct {
	Measures   map[string]MeasureDefinition
	Dimensions map[string]DimensionDefinition
}

type RateCard struct {
	Extends    *string
	Operations map[string]OperationPricing
}

type PricingConfig struct {
	Operations map[string]OperationDefinition
	RateCards  map[string]RateCard
}

type BucketDefinition struct {
	Priority int
	Expiry   ExpiryPolicy
}

type CreditPolicy struct {
	Type  string
	Limit *Amount
}

type GrantAward struct {
	Recipient string
	Amount    Amount
	Bucket    string
	Expiry    *ExpiryPolicy
}

type GrantProgram struct {
	Trigger             string
	Awards              []GrantAward
	Availability        *Availability
	EligibilityPlans    []string
	EligibilityRegions  []string
	MaxAwardsPerSubject int
	IdempotencyScope    string
}

type CreditDisplay struct {
	Currency      string `json:"currency"`
	UnitsPerMajor Amount `json:"unitsPerMajor"`
}

type CreditsConfig struct {
	Buckets       map[string]BucketDefinition
	DefaultBucket *string
	Policies      map[string]CreditPolicy
	GrantPrograms map[string]GrantProgram
	Display       *CreditDisplay
}

type FeatureDefinition struct {
	Type    string
	Default any
	Values  []string
	Minimum *int
	Maximum *int
	Pattern *string
}

type EntitlementsConfig struct {
	Features map[string]FeatureDefinition
}

type OperationAdmission struct {
	MaxInFlight int
}

type AdmissionPolicy struct {
	DeferredSettlement map[string]string
	MaxInFlight        *int
	Operations         map[string]OperationAdmission
}

type AdmissionConfig struct {
	Policies map[string]AdmissionPolicy
}

type CreditAllowance struct {
	Amount   Amount
	Priority int
	Window   Window
}

type QuotaDefinition struct {
	Operation     string
	Measure       string
	Limit         Amount
	Window        Window
	Enforcement   string
	EmitAtPercent []int
}

type PlanEvolution struct {
	DefaultRollout string
}

type PlanDefinition struct {
	DisplayName       string
	Rank              int
	Tier              int
	Description       *string
	RateCard          *string
	AllowedOperations []string
	OperationAccess   string
	Features          map[string]any
	CreditAllowance   *CreditAllowance
	Quotas            map[string]QuotaDefinition
	CreditPolicy      *string
	AdmissionPolicy   *string
	Evolution         PlanEvolution
}

type ProviderDefinition struct {
	Type    string
	Adapter *string
}

// ProviderID is either a scalar provider identifier or environment bindings.
// Its representation is private so a value cannot contain both forms.
type ProviderID struct{ value any }

// ScalarProviderID constructs a provider ID shared by the current publication environment.
func ScalarProviderID(id string) ProviderID { return ProviderID{value: id} }

// BoundProviderID constructs environment-specific provider IDs, copying the input.
func BoundProviderID(bindings map[ProviderEnvironment]string) ProviderID {
	copy := make(map[string]string, len(bindings))
	for env, id := range bindings {
		copy[string(env)] = id
	}
	return ProviderID{value: copy}
}

// Resolve selects the provider identifier for the given environment.
func (id ProviderID) Resolve(environment ProviderEnvironment) (string, error) {
	switch value := id.value.(type) {
	case nil:
		return "", nil
	case string:
		return value, nil
	case map[string]string:
		result, ok := value[string(environment)]
		if !ok {
			return "", newConfigError("provider reference has no ID for environment "+string(environment), nil)
		}
		return result, nil
	default:
		return "", newConfigError("invalid provider ID", nil)
	}
}
func (id ProviderID) canonical() any {
	if bindings, ok := id.value.(map[string]string); ok {
		return maps.Clone(bindings)
	}
	return id.value
}
func (id ProviderID) isBound() bool  { _, ok := id.value.(map[string]string); return ok }
func (id ProviderID) scalar() string { value, _ := id.value.(string); return value }

// ProviderReference retains each provider identifier as one scalar-or-bindings value.
type ProviderReference struct {
	Type       string
	PriceID    ProviderID
	ProductID  ProviderID
	ObjectKind *string
	ExternalID ProviderID
}

type OfferPrice struct {
	AmountMinor int64  `json:"amountMinor"`
	Currency    string `json:"currency"`
	TaxBehavior string `json:"taxBehavior"`
}

type OfferQuantity struct {
	Minimum int `json:"minimum"`
	Maximum int `json:"maximum"`
	Default int `json:"default"`
}

type CycleGrant struct {
	Amount  Amount
	Bucket  string
	Renewal string
	Expiry  ExpiryPolicy
}

type CommerceOffer struct {
	Type            string
	DisplayName     string
	Description     *string
	SortOrder       int
	Availability    *Availability
	Price           OfferPrice
	Providers       map[string]ProviderReference
	Plan            *string
	BillingInterval *BillingInterval
	Trial           *BillingInterval
	CycleGrant      *CycleGrant
	CreditsPerUnit  *Amount
	Quantity        *OfferQuantity
	Bucket          *string
	Expiry          *ExpiryPolicy
	LotBehavior     string
}

type SubscriptionChangePolicy struct {
	Effective      string
	Proration      string
	PaymentFailure string
}

type DecimalRange struct {
	Minimum Amount
	Maximum Amount
	Default Amount
}

type AutoRechargeLimits struct {
	MaxPurchases          int
	Window                Window
	MaxChargeMinor        int64
	Cooldown              Duration
	MaxConsecutiveFailure int
	FailureAction         string
}

type AutoRechargeGuardrails struct {
	EligibleTopups []string
	BalanceBelow   DecimalRange
	RearmAbove     Amount
	Quantity       OfferQuantity
	Limits         AutoRechargeLimits
}

type CommerceConfig struct {
	Providers           map[string]ProviderDefinition
	Offers              map[string]CommerceOffer
	SubscriptionChanges map[string]SubscriptionChangePolicy
	AutoRecharge        *AutoRechargeGuardrails
}

type PlanRollout struct {
	Effective     string
	IncludePinned bool
}

type CatalogRollout struct {
	Plans map[string]PlanRollout
}
