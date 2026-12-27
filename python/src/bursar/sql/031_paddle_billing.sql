-- Migration: 031_paddle_billing.sql
-- Purpose: Publish Paddle prices and guard checkout creation and webhook attribution.
-- Depends on: The catalog, checkout and runtime roles installed by migrations 001 through 030.
-- Security: Retain the catalog functions' existing ownership and grants. Only the
--   tenant runtime can claim dispatches or check a session under forced RLS.

-- BEGIN GENERATED CATALOG SHAPE SCHEMA
-- Embed the generated catalog shape contract in PostgreSQL so write-boundary
-- and projection validators share structural definitions with the SDKs.
CREATE OR REPLACE FUNCTION bursar.catalog_document_shape_schema()
RETURNS jsonb
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
SET search_path TO ''
AS $function$
    SELECT $catalog_json${"$defs":{"AdmissionConfig":{"additionalProperties":false,"properties":{"policies":{"additionalProperties":{"$ref":"#/$defs/AdmissionPolicy"},"type":"object"}},"type":"object"},"AdmissionPolicy":{"additionalProperties":false,"properties":{"max_in_flight":{"anyOf":[{"type":"integer"},{"type":"null"}]},"operations":{"additionalProperties":{"$ref":"#/$defs/OperationAdmission"},"type":"object"}},"type":"object"},"AfterGrantExpiry":{"additionalProperties":false,"properties":{"type":{"const":"after_grant","type":"string"},"interval":{"$ref":"#/$defs/BillingInterval"},"timezone":{"type":"string"}},"required":["type","interval"],"type":"object"},"AutoRechargeGuardrails":{"additionalProperties":false,"properties":{"eligible_topups":{"items":{"type":"string"},"type":"array"},"balance_below":{"$ref":"#/$defs/DecimalRange"},"rearm_above":{"type":"string"},"quantity":{"$ref":"#/$defs/IntegerRange"},"limits":{"$ref":"#/$defs/AutoRechargeLimits"}},"required":["eligible_topups","balance_below","rearm_above","quantity","limits"],"type":"object"},"AutoRechargeLimits":{"additionalProperties":false,"properties":{"max_purchases":{"type":"integer"},"window":{"anyOf":[{"$ref":"#/$defs/CalendarWindow"},{"$ref":"#/$defs/RollingWindow"}]},"max_charge_minor":{"type":"integer"},"cooldown":{"$ref":"#/$defs/Duration"},"max_consecutive_failures":{"type":"integer"},"failure_action":{"const":"pause","type":"string"}},"required":["max_purchases","window","max_charge_minor","cooldown"],"type":"object"},"Availability":{"additionalProperties":false,"properties":{"starts_at":{"anyOf":[{"type":"string"},{"type":"null"}]},"ends_at":{"anyOf":[{"type":"string"},{"type":"null"}]},"regions":{"items":{"type":"string"},"type":"array"}},"type":"object"},"BillingInterval":{"additionalProperties":false,"properties":{"unit":{"enum":["day","week","month","year"],"type":"string"},"count":{"type":"integer"}},"required":["unit"],"type":"object"},"BooleanFeature":{"additionalProperties":false,"properties":{"type":{"const":"boolean","type":"string"},"default":{"type":"boolean"}},"required":["type","default"],"type":"object"},"BucketDefinition":{"additionalProperties":false,"properties":{"priority":{"type":"integer"},"expiry":{"oneOf":[{"$ref":"#/$defs/NeverExpiry"},{"$ref":"#/$defs/AfterGrantExpiry"},{"$ref":"#/$defs/EndOfWindowExpiry"},{"$ref":"#/$defs/FixedExpiry"},{"$ref":"#/$defs/SubscriptionEndExpiry"}]}},"required":["priority"],"type":"object"},"CalendarWindow":{"additionalProperties":false,"properties":{"type":{"const":"calendar","type":"string"},"unit":{"enum":["day","week","month","year"],"type":"string"},"count":{"type":"integer"},"timezone":{"type":"string"}},"required":["type","unit"],"type":"object"},"CatalogConfig":{"additionalProperties":false,"properties":{"default_plan":{"anyOf":[{"type":"string"},{"type":"null"}]},"subscription_end_plan":{"anyOf":[{"type":"string"},{"type":"null"}]}},"type":"object"},"ChargeUnmatched":{"additionalProperties":false,"properties":{"action":{"const":"charge","type":"string"},"charge":{"oneOf":[{"$ref":"#/$defs/FlatCharge"},{"$ref":"#/$defs/PerUnitCharge"},{"$ref":"#/$defs/PackageCharge"},{"$ref":"#/$defs/GraduatedCharge"},{"$ref":"#/$defs/VolumeCharge"},{"$ref":"#/$defs/ExpressionCharge"},{"$ref":"#/$defs/SumCharge"}]}},"required":["action","charge"],"type":"object"},"CommerceConfig":{"additionalProperties":false,"properties":{"providers":{"additionalProperties":{"oneOf":[{"$ref":"#/$defs/StripeProvider"},{"$ref":"#/$defs/DodoProvider"},{"$ref":"#/$defs/PaddleProvider"},{"$ref":"#/$defs/CustomProvider"}]},"type":"object"},"offers":{"additionalProperties":{"oneOf":[{"$ref":"#/$defs/SubscriptionOffer"},{"$ref":"#/$defs/TopupOffer"}]},"type":"object"},"subscription_changes":{"anyOf":[{"$ref":"#/$defs/SubscriptionChanges"},{"type":"null"}]},"auto_recharge":{"anyOf":[{"$ref":"#/$defs/AutoRechargeGuardrails"},{"type":"null"}]}},"type":"object"},"CreditAllowance":{"additionalProperties":false,"properties":{"amount":{"type":"string"},"priority":{"type":"integer"},"window":{"oneOf":[{"$ref":"#/$defs/CalendarWindow"},{"$ref":"#/$defs/RollingWindow"},{"$ref":"#/$defs/PlanAssignmentWindow"}]}},"required":["amount","priority","window"],"type":"object"},"CreditDisplay":{"additionalProperties":false,"properties":{"currency":{"type":"string"},"units_per_major":{"type":"string"}},"required":["currency","units_per_major"],"type":"object"},"CreditLinePolicy":{"additionalProperties":false,"properties":{"type":{"const":"credit_line","type":"string"},"limit":{"type":"string"}},"required":["type","limit"],"type":"object"},"CreditsConfig":{"additionalProperties":false,"properties":{"on_signup":{"anyOf":[{"type":"string"},{"type":"null"}]},"buckets":{"additionalProperties":{"$ref":"#/$defs/BucketDefinition"},"type":"object"},"default_bucket":{"anyOf":[{"type":"string"},{"type":"null"}]},"policies":{"additionalProperties":{"oneOf":[{"$ref":"#/$defs/PrepaidCreditPolicy"},{"$ref":"#/$defs/CreditLinePolicy"}]},"type":"object"},"grant_programs":{"additionalProperties":{"$ref":"#/$defs/GrantProgram"},"type":"object"},"display":{"anyOf":[{"$ref":"#/$defs/CreditDisplay"},{"type":"null"}]}},"type":"object"},"CustomObjectReference":{"additionalProperties":false,"properties":{"type":{"const":"custom_object","type":"string"},"object_kind":{"enum":["subscription","one_time"],"type":"string"},"external_id":{"anyOf":[{"type":"string"},{"additionalProperties":{"type":"string"},"minProperties":1,"propertyNames":{"enum":["test","live","sandbox"]},"type":"object"}]}},"required":["type","object_kind","external_id"],"type":"object"},"CustomProvider":{"additionalProperties":false,"properties":{"type":{"const":"custom","type":"string"},"adapter":{"type":"string"}},"required":["type","adapter"],"type":"object"},"CycleGrant":{"additionalProperties":false,"properties":{"amount":{"type":"string"},"bucket":{"type":"string"},"renewal":{"enum":["replace_previous","accumulate"],"type":"string"},"expiry":{"oneOf":[{"$ref":"#/$defs/NeverExpiry"},{"$ref":"#/$defs/AfterGrantExpiry"},{"$ref":"#/$defs/EndOfWindowExpiry"},{"$ref":"#/$defs/FixedExpiry"},{"$ref":"#/$defs/SubscriptionEndExpiry"}]}},"required":["amount","bucket","renewal"],"type":"object"},"DecimalRange":{"additionalProperties":false,"properties":{"minimum":{"type":"string"},"maximum":{"type":"string"},"default":{"type":"string"}},"required":["minimum","maximum","default"],"type":"object"},"DimensionDefinition":{"additionalProperties":false,"properties":{"type":{"enum":["string","number","boolean"],"type":"string"},"required":{"type":"boolean"}},"required":["type"],"type":"object"},"DodoProductReference":{"additionalProperties":false,"properties":{"type":{"const":"dodo_product","type":"string"},"product_id":{"anyOf":[{"type":"string"},{"additionalProperties":{"type":"string"},"minProperties":1,"propertyNames":{"enum":["test","live","sandbox"]},"type":"object"}]}},"required":["product_id"],"type":"object"},"DodoProvider":{"additionalProperties":false,"properties":{"type":{"const":"dodo","type":"string"}},"required":["type"],"type":"object"},"Duration":{"additionalProperties":false,"properties":{"unit":{"enum":["second","minute","hour","day","week"],"type":"string"},"count":{"type":"integer"}},"required":["unit","count"],"type":"object"},"EndOfWindowExpiry":{"additionalProperties":false,"properties":{"type":{"const":"end_of_window","type":"string"},"window":{"anyOf":[{"$ref":"#/$defs/CalendarWindow"},{"$ref":"#/$defs/PlanAssignmentWindow"}]}},"required":["type","window"],"type":"object"},"EntitlementsConfig":{"additionalProperties":false,"properties":{"features":{"additionalProperties":{"oneOf":[{"$ref":"#/$defs/BooleanFeature"},{"$ref":"#/$defs/EnumFeature"},{"$ref":"#/$defs/IntegerFeature"},{"$ref":"#/$defs/StringFeature"}]},"type":"object"}},"type":"object"},"EnumFeature":{"additionalProperties":false,"properties":{"type":{"const":"enum","type":"string"},"values":{"items":{"type":"string"},"type":"array"},"default":{"type":"string"}},"required":["type","values","default"],"type":"object"},"EqualMatcher":{"additionalProperties":false,"properties":{"op":{"const":"eq","type":"string"},"value":{"anyOf":[{"type":"string"},{"type":"number"},{"type":"boolean"}]}},"required":["op","value"],"type":"object"},"ExpressionCharge":{"additionalProperties":false,"properties":{"type":{"const":"expression","type":"string"},"formula":{"type":"string"}},"required":["type","formula"],"type":"object"},"FixedExpiry":{"additionalProperties":false,"properties":{"type":{"const":"fixed_at","type":"string"},"at":{"type":"string"}},"required":["type","at"],"type":"object"},"FlatCharge":{"additionalProperties":false,"properties":{"type":{"const":"flat","type":"string"},"amount":{"type":"string"}},"required":["type","amount"],"type":"object"},"GraduatedCharge":{"additionalProperties":false,"properties":{"type":{"const":"graduated","type":"string"},"measure":{"type":"string"},"tiers":{"items":{"$ref":"#/$defs/GraduatedTier"},"type":"array"}},"required":["type","measure","tiers"],"type":"object"},"GraduatedTier":{"additionalProperties":false,"properties":{"up_to":{"anyOf":[{"type":"string"},{"type":"null"}]},"rate":{"type":"string"}},"required":["rate"],"type":"object"},"GrantAward":{"additionalProperties":false,"properties":{"recipient":{"enum":["subject","referrer"],"type":"string"},"amount":{"type":"string"},"bucket":{"type":"string"},"expiry":{"anyOf":[{"oneOf":[{"$ref":"#/$defs/NeverExpiry"},{"$ref":"#/$defs/AfterGrantExpiry"},{"$ref":"#/$defs/EndOfWindowExpiry"},{"$ref":"#/$defs/FixedExpiry"},{"$ref":"#/$defs/SubscriptionEndExpiry"}]},{"type":"null"}]}},"required":["amount","bucket"],"type":"object"},"GrantEligibility":{"additionalProperties":false,"properties":{"plans":{"items":{"type":"string"},"type":"array"},"regions":{"items":{"type":"string"},"type":"array"}},"type":"object"},"GrantProgram":{"additionalProperties":false,"if":{"properties":{"trigger":{"const":"account_created"}},"required":["trigger"]},"properties":{"trigger":{"enum":["account_created","referral_completed","promo_code_redeemed","manual"],"type":"string"},"awards":{"items":{"$ref":"#/$defs/GrantAward"},"type":"array"},"availability":{"anyOf":[{"$ref":"#/$defs/Availability"},{"type":"null"}]},"eligibility":{"$ref":"#/$defs/GrantEligibility"},"max_awards_per_subject":{"type":"integer"},"idempotency_scope":{"enum":["subject","event"],"type":"string"}},"required":["trigger","awards"],"then":{"properties":{"idempotency_scope":{"const":"subject"},"max_awards_per_subject":{"const":1}}},"type":"object"},"InMatcher":{"additionalProperties":false,"properties":{"op":{"const":"in","type":"string"},"values":{"items":{"anyOf":[{"type":"string"},{"type":"number"},{"type":"boolean"}]},"type":"array"}},"required":["op","values"],"type":"object"},"IntegerFeature":{"additionalProperties":false,"properties":{"type":{"const":"integer","type":"string"},"default":{"type":"integer"},"minimum":{"anyOf":[{"type":"integer"},{"type":"null"}]},"maximum":{"anyOf":[{"type":"integer"},{"type":"null"}]}},"required":["type","default"],"type":"object"},"IntegerRange":{"additionalProperties":false,"properties":{"minimum":{"type":"integer"},"maximum":{"type":"integer"},"default":{"type":"integer"}},"required":["minimum","maximum","default"],"type":"object"},"MeasureDefinition":{"additionalProperties":false,"properties":{"unit":{"type":"string"},"required":{"type":"boolean"}},"required":["unit"],"type":"object"},"NeverExpiry":{"additionalProperties":false,"properties":{"type":{"const":"never","type":"string"}},"required":["type"],"type":"object"},"NotInMatcher":{"additionalProperties":false,"properties":{"op":{"const":"not_in","type":"string"},"values":{"items":{"anyOf":[{"type":"string"},{"type":"number"},{"type":"boolean"}]},"type":"array"}},"required":["op","values"],"type":"object"},"OfferPrice":{"additionalProperties":false,"properties":{"amount_minor":{"type":"integer"},"currency":{"type":"string"},"tax_behavior":{"enum":["inclusive","exclusive","unspecified"],"type":"string"}},"required":["amount_minor","currency"],"type":"object"},"OperationAdmission":{"additionalProperties":false,"properties":{"max_in_flight":{"type":"integer"}},"required":["max_in_flight"],"type":"object"},"OperationDefinition":{"additionalProperties":false,"properties":{"measures":{"additionalProperties":{"$ref":"#/$defs/MeasureDefinition"},"type":"object"},"charge":{"anyOf":[{"oneOf":[{"$ref":"#/$defs/FlatCharge"},{"$ref":"#/$defs/PerUnitCharge"},{"$ref":"#/$defs/PackageCharge"},{"$ref":"#/$defs/GraduatedCharge"},{"$ref":"#/$defs/VolumeCharge"},{"$ref":"#/$defs/ExpressionCharge"},{"$ref":"#/$defs/SumCharge"}]},{"type":"null"}]},"dimensions":{"additionalProperties":{"$ref":"#/$defs/DimensionDefinition"},"type":"object"}},"type":"object"},"OperationPricing":{"additionalProperties":false,"properties":{"rules":{"items":{"$ref":"#/$defs/PriceRule"},"type":"array"},"unmatched":{"oneOf":[{"$ref":"#/$defs/RejectUnmatched"},{"$ref":"#/$defs/ChargeUnmatched"}]}},"required":["unmatched"],"type":"object"},"PackageCharge":{"additionalProperties":false,"properties":{"type":{"const":"package","type":"string"},"measure":{"type":"string"},"units":{"type":"string"},"amount":{"type":"string"},"rounding":{"enum":["ceil","floor","nearest"],"type":"string"}},"required":["type","measure","units","amount"],"type":"object"},"PaddlePriceReference":{"additionalProperties":false,"properties":{"type":{"const":"paddle_price","type":"string"},"price_id":{"anyOf":[{"type":"string"},{"additionalProperties":{"type":"string"},"minProperties":1,"propertyNames":{"enum":["test","live","sandbox"]},"type":"object"}]}},"required":["price_id"],"type":"object"},"PaddleProvider":{"additionalProperties":false,"properties":{"type":{"const":"paddle","type":"string"}},"required":["type"],"type":"object"},"PerUnitCharge":{"additionalProperties":false,"properties":{"type":{"const":"per_unit","type":"string"},"measure":{"type":"string"},"rate":{"type":"string"},"unit_size":{"type":"string"}},"required":["type","measure","rate"],"type":"object"},"PlanAssignmentWindow":{"additionalProperties":false,"properties":{"type":{"const":"plan_assignment","type":"string"},"interval":{"$ref":"#/$defs/BillingInterval"},"timezone":{"type":"string"}},"required":["type","interval"],"type":"object"},"PlanDefinition":{"additionalProperties":false,"properties":{"tier":{"type":"integer"},"display_name":{"type":"string"},"rank":{"type":"integer"},"description":{"anyOf":[{"type":"string"},{"type":"null"}]},"rate_card":{"anyOf":[{"type":"string"},{"type":"null"}]},"allowed_operations":{"anyOf":[{"enum":["all","none"],"type":"string"},{"items":{"type":"string"},"type":"array"}]},"features":{"additionalProperties":{"anyOf":[{"type":"boolean"},{"type":"integer"},{"type":"string"}]},"type":"object"},"credit_allowance":{"anyOf":[{"$ref":"#/$defs/CreditAllowance"},{"type":"null"}]},"quotas":{"additionalProperties":{"$ref":"#/$defs/QuotaDefinition"},"type":"object"},"credit_policy":{"anyOf":[{"type":"string"},{"type":"null"}]},"admission_policy":{"anyOf":[{"type":"string"},{"type":"null"}]},"evolution":{"anyOf":[{"$ref":"#/$defs/PlanEvolution"},{"type":"null"}]}},"required":["display_name"],"type":"object"},"PlanEvolution":{"additionalProperties":false,"properties":{"default_rollout":{"enum":["immediate","next_renewal","new_assignments_only"],"type":"string"}},"required":["default_rollout"],"type":"object"},"PrefixMatcher":{"additionalProperties":false,"properties":{"op":{"const":"prefix","type":"string"},"value":{"type":"string"}},"required":["op","value"],"type":"object"},"PrepaidCreditPolicy":{"additionalProperties":false,"properties":{"type":{"const":"prepaid","type":"string"}},"required":["type"],"type":"object"},"PriceRule":{"additionalProperties":false,"properties":{"when":{"additionalProperties":{"oneOf":[{"$ref":"#/$defs/EqualMatcher"},{"$ref":"#/$defs/InMatcher"},{"$ref":"#/$defs/NotInMatcher"},{"$ref":"#/$defs/PrefixMatcher"},{"$ref":"#/$defs/RangeMatcher"}]},"minProperties":1,"type":"object"},"charge":{"oneOf":[{"$ref":"#/$defs/FlatCharge"},{"$ref":"#/$defs/PerUnitCharge"},{"$ref":"#/$defs/PackageCharge"},{"$ref":"#/$defs/GraduatedCharge"},{"$ref":"#/$defs/VolumeCharge"},{"$ref":"#/$defs/ExpressionCharge"},{"$ref":"#/$defs/SumCharge"}]}},"required":["when","charge"],"type":"object"},"PricingConfig":{"additionalProperties":false,"properties":{"operations":{"additionalProperties":{"$ref":"#/$defs/OperationDefinition"},"type":"object"},"rate_cards":{"additionalProperties":{"$ref":"#/$defs/RateCard"},"type":"object"}},"required":["operations"],"type":"object"},"QuantityBounds":{"additionalProperties":false,"properties":{"minimum":{"type":"integer"},"maximum":{"type":"integer"},"default":{"type":"integer"}},"type":"object"},"QuotaDefinition":{"additionalProperties":false,"properties":{"operation":{"type":"string"},"measure":{"type":"string"},"limit":{"type":"string"},"window":{"oneOf":[{"$ref":"#/$defs/CalendarWindow"},{"$ref":"#/$defs/RollingWindow"},{"$ref":"#/$defs/PlanAssignmentWindow"}]},"enforcement":{"enum":["block","allow"],"type":"string"},"emit_at_percent":{"items":{"type":"integer"},"type":"array"}},"required":["operation","measure","limit","window","enforcement"],"type":"object"},"RangeMatcher":{"additionalProperties":false,"properties":{"op":{"const":"range","type":"string"},"gt":{"anyOf":[{"type":"string"},{"type":"null"}]},"gte":{"anyOf":[{"type":"string"},{"type":"null"}]},"lt":{"anyOf":[{"type":"string"},{"type":"null"}]},"lte":{"anyOf":[{"type":"string"},{"type":"null"}]}},"required":["op"],"type":"object"},"RateCard":{"additionalProperties":false,"properties":{"extends":{"anyOf":[{"type":"string"},{"type":"null"}]},"operations":{"additionalProperties":{"$ref":"#/$defs/OperationPricing"},"type":"object"}},"type":"object"},"RejectUnmatched":{"additionalProperties":false,"properties":{"action":{"const":"reject","type":"string"}},"required":["action"],"type":"object"},"RollingWindow":{"additionalProperties":false,"properties":{"type":{"const":"rolling","type":"string"},"duration":{"$ref":"#/$defs/Duration"}},"required":["type","duration"],"type":"object"},"StringFeature":{"additionalProperties":false,"properties":{"type":{"const":"string","type":"string"},"default":{"type":"string"},"pattern":{"anyOf":[{"type":"string"},{"type":"null"}]}},"required":["type","default"],"type":"object"},"StripePriceReference":{"additionalProperties":false,"properties":{"type":{"const":"stripe_price","type":"string"},"price_id":{"anyOf":[{"type":"string"},{"additionalProperties":{"type":"string"},"minProperties":1,"propertyNames":{"enum":["test","live","sandbox"]},"type":"object"}]}},"required":["price_id"],"type":"object"},"StripeProvider":{"additionalProperties":false,"properties":{"type":{"const":"stripe","type":"string"}},"required":["type"],"type":"object"},"SubscriptionChangePolicy":{"additionalProperties":false,"properties":{"effective":{"enum":["immediate","renewal"],"type":"string"},"proration":{"enum":["prorated","none"],"type":"string"},"payment_failure":{"enum":["prevent_change","apply_change"],"type":"string"}},"required":["effective","proration"],"type":"object"},"SubscriptionChanges":{"additionalProperties":false,"properties":{"upgrade":{"anyOf":[{"$ref":"#/$defs/SubscriptionChangePolicy"},{"type":"null"}]},"downgrade":{"anyOf":[{"$ref":"#/$defs/SubscriptionChangePolicy"},{"type":"null"}]},"lateral":{"anyOf":[{"$ref":"#/$defs/SubscriptionChangePolicy"},{"type":"null"}]},"cadence_change":{"anyOf":[{"$ref":"#/$defs/SubscriptionChangePolicy"},{"type":"null"}]}},"type":"object"},"SubscriptionEndExpiry":{"additionalProperties":false,"properties":{"type":{"const":"subscription_end","type":"string"}},"required":["type"],"type":"object"},"SubscriptionOffer":{"additionalProperties":false,"properties":{"display_name":{"type":"string"},"description":{"anyOf":[{"type":"string"},{"type":"null"}]},"sort_order":{"type":"integer"},"availability":{"anyOf":[{"$ref":"#/$defs/Availability"},{"type":"null"}]},"price":{"$ref":"#/$defs/OfferPrice"},"providers":{"additionalProperties":{"anyOf":[{"$ref":"#/$defs/StripePriceReference"},{"$ref":"#/$defs/DodoProductReference"},{"$ref":"#/$defs/PaddlePriceReference"},{"$ref":"#/$defs/CustomObjectReference"}]},"minProperties":1,"type":"object"},"type":{"const":"subscription","type":"string"},"plan":{"type":"string"},"billing_interval":{"$ref":"#/$defs/BillingInterval"},"trial":{"anyOf":[{"$ref":"#/$defs/BillingInterval"},{"type":"null"}]},"cycle_grant":{"anyOf":[{"$ref":"#/$defs/CycleGrant"},{"type":"null"}]}},"required":["display_name","price","providers","type","plan","billing_interval"],"type":"object"},"SumCharge":{"additionalProperties":false,"properties":{"type":{"const":"sum","type":"string"},"components":{"items":{"oneOf":[{"$ref":"#/$defs/FlatCharge"},{"$ref":"#/$defs/PerUnitCharge"},{"$ref":"#/$defs/PackageCharge"},{"$ref":"#/$defs/GraduatedCharge"},{"$ref":"#/$defs/VolumeCharge"},{"$ref":"#/$defs/ExpressionCharge"},{"$ref":"#/$defs/SumCharge"}]},"type":"array"}},"required":["type","components"],"type":"object"},"TopupOffer":{"additionalProperties":false,"properties":{"display_name":{"type":"string"},"description":{"anyOf":[{"type":"string"},{"type":"null"}]},"sort_order":{"type":"integer"},"availability":{"anyOf":[{"$ref":"#/$defs/Availability"},{"type":"null"}]},"price":{"$ref":"#/$defs/OfferPrice"},"providers":{"additionalProperties":{"anyOf":[{"$ref":"#/$defs/StripePriceReference"},{"$ref":"#/$defs/DodoProductReference"},{"$ref":"#/$defs/PaddlePriceReference"},{"$ref":"#/$defs/CustomObjectReference"}]},"minProperties":1,"type":"object"},"type":{"const":"topup","type":"string"},"credits_per_unit":{"type":"string"},"quantity":{"$ref":"#/$defs/QuantityBounds"},"bucket":{"type":"string"},"expiry":{"anyOf":[{"oneOf":[{"$ref":"#/$defs/NeverExpiry"},{"$ref":"#/$defs/AfterGrantExpiry"},{"$ref":"#/$defs/EndOfWindowExpiry"},{"$ref":"#/$defs/FixedExpiry"},{"$ref":"#/$defs/SubscriptionEndExpiry"}]},{"type":"null"}]},"lot_behavior":{"enum":["separate_lots","merge_and_refresh"],"type":"string"}},"required":["display_name","price","providers","type","credits_per_unit","bucket"],"type":"object"},"VolumeCharge":{"additionalProperties":false,"properties":{"type":{"const":"volume","type":"string"},"measure":{"type":"string"},"tiers":{"items":{"$ref":"#/$defs/GraduatedTier"},"type":"array"}},"required":["type","measure","tiers"],"type":"object"}},"additionalProperties":false,"properties":{"version":{"const":1,"type":"integer"},"catalog":{"$ref":"#/$defs/CatalogConfig"},"pricing":{"anyOf":[{"$ref":"#/$defs/PricingConfig"},{"type":"null"}]},"credits":{"$ref":"#/$defs/CreditsConfig"},"entitlements":{"$ref":"#/$defs/EntitlementsConfig"},"admission":{"$ref":"#/$defs/AdmissionConfig"},"plans":{"additionalProperties":{"$ref":"#/$defs/PlanDefinition"},"type":"object"},"commerce":{"$ref":"#/$defs/CommerceConfig"}},"required":["version"],"type":"object"}$catalog_json$::jsonb
$function$;
-- END GENERATED CATALOG SHAPE SCHEMA

-- Paddle has no client-supplied idempotency key for transaction creation.
-- A lost response must not reopen dispatch. Reconcile before starting a new intent.
ALTER TABLE bursar.billing_checkout_intents ADD COLUMN dispatch_started_at timestamptz
CHECK (dispatch_started_at IS NULL OR pg_catalog.isfinite(dispatch_started_at));
GRANT UPDATE (dispatch_started_at) ON bursar.billing_checkout_intents TO bursar_runtime;

GRANT CREATE ON SCHEMA bursar TO bursar_runtime;
SET LOCAL ROLE bursar_runtime;

CREATE FUNCTION bursar.claim_checkout_dispatch(p_intent_id uuid)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
BEGIN
    UPDATE bursar.billing_checkout_intents AS intent
    SET dispatch_started_at = clock_timestamp()
    WHERE intent.id = p_intent_id
      AND intent.provider_environment = bursar.current_provider_environment()
      AND intent.status = 'open' AND intent.expires_at > clock_timestamp()
      AND intent.dispatch_started_at IS NULL
      AND intent.provider_session_id IS NULL AND intent.checkout_url IS NULL
      AND NOT EXISTS (
          SELECT FROM bursar.subjects
          WHERE id IN (intent.subject_id, intent.account_id) AND pseudonymized_at IS NOT NULL
      );
    RETURN FOUND;
END
$$;

-- Allow verified settlements even after a failed attempt or local expiry.
-- Matching the original session also prevents replay of copied custom_data.
CREATE FUNCTION bursar.checkout_session_matches(
    p_intent_id uuid,
    p_account_id uuid,
    p_provider text,
    p_provider_session_id text
)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $$
    SELECT EXISTS (
        SELECT FROM bursar.billing_checkout_intents
        WHERE id = p_intent_id AND account_id = p_account_id
          AND provider_environment = bursar.current_provider_environment()
          AND provider = p_provider AND provider_session_id = p_provider_session_id
    )
$$;

REVOKE ALL ON FUNCTION
bursar.claim_checkout_dispatch(uuid),
bursar.checkout_session_matches(uuid, uuid, text, text)
FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
bursar.claim_checkout_dispatch(uuid),
bursar.checkout_session_matches(uuid, uuid, text, text)
TO bursar_client;

COMMENT ON FUNCTION bursar.claim_checkout_dispatch(uuid)
IS 'Atomically reserve one external checkout creation for an open intent in this tenant and environment.';
COMMENT ON FUNCTION bursar.checkout_session_matches(uuid, uuid, text, text)
IS 'Verify the provider, account and original checkout session without exposing the checkout URL.';

-- Paddle may assign the customer only after checkout. Concurrent first
-- purchases cannot replace a customer that already owns portal access.
CREATE OR REPLACE FUNCTION bursar.upsert_billing_customer(
    p_subject_id uuid,
    p_provider text,
    p_provider_customer_id text,
    p_email text DEFAULT NULL
)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_pseudonymized boolean;
    v_id uuid;
    v_environment text := bursar.current_provider_environment();

BEGIN
    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(
           p_provider_customer_id,
           255
       )
       OR (
           p_email IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_email, 320)
       )
    THEN
        RAISE EXCEPTION 'invalid billing customer' USING ERRCODE='22023';

    END IF;

    v_pseudonymized := (bursar.lock_subject(p_subject_id)).pseudonymized_at IS NOT NULL;

    INSERT INTO bursar.billing_customers AS customer(
        subject_id,provider,provider_environment,provider_customer_id,email
    )
    VALUES (
        p_subject_id,p_provider,v_environment,p_provider_customer_id,
        CASE WHEN v_pseudonymized THEN NULL ELSE p_email END
    )
    ON CONFLICT (
        tenant_id,
        subject_id,
        provider,
        provider_environment
    ) DO UPDATE
    SET provider_customer_id = EXCLUDED.provider_customer_id,
        email = CASE WHEN p_provider = 'paddle' AND NOT v_pseudonymized
            THEN COALESCE(EXCLUDED.email, customer.email)
            ELSE EXCLUDED.email
        END
    WHERE p_provider <> 'paddle' OR customer.provider_customer_id = EXCLUDED.provider_customer_id
    RETURNING id INTO v_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Paddle customer already bound to a different identity' USING ERRCODE = '23505';
    END IF;

    RETURN v_id;

END $$;

-- Replace the catalog publisher in place to preserve its signature, grants
-- and transactional projection of the normalized document.
CREATE OR REPLACE FUNCTION bursar.publish_and_activate_catalog(
    p_yaml_schema_version integer,
    p_source_document jsonb,
    p_label text DEFAULT NULL,
    p_activate boolean DEFAULT TRUE,
    p_rollout jsonb DEFAULT '{"plans": {}}'::jsonb
)
RETURNS TABLE (
    revision_id uuid,
    revision_no bigint,
    status bursar.catalog_revision_status
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_revision uuid;
    v_no bigint;
    v_digest bytea;
    v_default_bucket text;
    v_plans jsonb := COALESCE(p_source_document->'plans', '{}'::jsonb);
    v_operations jsonb := COALESCE(p_source_document #> '{pricing,operations}', '{}'::jsonb);
    v_cards jsonb := COALESCE(p_source_document #> '{pricing,rate_cards}', '{}'::jsonb);
    v_provider_environment text := bursar.current_provider_environment();
    v_status bursar.catalog_revision_status;
    v_binding record;
    v_provider_field text;
    v_reference_type text;
    v_reference jsonb;
    v_recharge jsonb := NULLIF(p_source_document #> '{commerce,auto_recharge}', 'null'::jsonb);
    v_eligible_topups text[];
BEGIN
    IF p_activate IS NULL
       OR p_yaml_schema_version IS NULL
       OR p_yaml_schema_version <> 1
       OR p_source_document IS NULL
       OR (NOT p_activate AND NOT bursar.valid_plan_rollout(p_rollout))
       OR (
           p_label IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_label, 255)
       )
    THEN
        RAISE EXCEPTION 'invalid_catalog' USING ERRCODE = '22023';
    END IF;

    PERFORM bursar.require_catalog_document_shape(p_source_document);

    -- These plan references stay in JSON, so ordinary foreign keys cannot
    -- protect signup, subscription termination or grant eligibility.
    IF EXISTS (
        WITH plan_refs AS (
            SELECT value AS plan_key FROM jsonb_each_text(p_source_document->'catalog')
            WHERE key IN ('default_plan', 'subscription_end_plan')
            UNION ALL
            SELECT jsonb_array_elements_text(program.value #> '{eligibility,plans}')
            FROM jsonb_each(p_source_document #> '{credits,grant_programs}') AS program
        )
        SELECT 1 FROM plan_refs WHERE NOT v_plans ? plan_key
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: catalog or grant eligibility references an unknown plan'
            USING ERRCODE = '22023';
    END IF;

    -- The schema fixes each provider's ID field and discriminator. Check that
    -- the reference belongs to the declared provider and bind bare IDs to
    -- the current environment before hashing. Rewrite each reference at most once.
    FOR v_binding IN
        SELECT offer.key AS offer_key, provider.key AS provider_key,
               provider.value AS reference,
               p_source_document #>> ARRAY['commerce','providers',provider.key,'type'] AS provider_type
        FROM jsonb_each(p_source_document #> '{commerce,offers}') AS offer
        CROSS JOIN LATERAL jsonb_each(offer.value->'providers') AS provider
    LOOP
        v_reference_type := CASE v_binding.provider_type
            WHEN 'stripe' THEN 'stripe_price'
            WHEN 'paddle' THEN 'paddle_price'
            WHEN 'dodo' THEN 'dodo_product'
            WHEN 'custom' THEN 'custom_object'
        END;
        v_provider_field := CASE v_binding.provider_type
            WHEN 'stripe' THEN 'price_id'
            WHEN 'paddle' THEN 'price_id'
            WHEN 'dodo' THEN 'product_id'
            WHEN 'custom' THEN 'external_id'
        END;
        -- Stripe and Paddle both use price_id. A supplied discriminator must
        -- still agree with the provider, including for environment maps.
        IF v_reference_type IS NULL OR NOT v_binding.reference ? v_provider_field
           OR (v_binding.reference ? 'type' AND v_binding.reference->>'type' IS DISTINCT FROM v_reference_type)
        THEN
            RAISE EXCEPTION 'unknown or incompatible catalog provider reference' USING ERRCODE = '22023';
        END IF;

        v_reference := v_binding.reference || jsonb_build_object('type', v_reference_type);
        IF jsonb_typeof(v_reference->v_provider_field) = 'string' THEN
            v_reference := jsonb_set(
                v_reference, ARRAY[v_provider_field],
                jsonb_build_object(v_provider_environment, v_reference->v_provider_field)
            );
        END IF;
        IF v_reference <> v_binding.reference THEN
            p_source_document := jsonb_set(p_source_document,
                ARRAY['commerce','offers',v_binding.offer_key,'providers',v_binding.provider_key], v_reference);
        END IF;
    END LOOP;

    -- Publication stores a fully expanded catalog. Shorthand is resolved by
    -- SDKs before this boundary so no accepted authoring field is ignored.
    IF COALESCE(p_source_document->'credits', '{}'::jsonb) ? 'on_signup'
       OR EXISTS (
           SELECT 1 FROM jsonb_each(v_operations) op
           WHERE op.value ? 'charge'
       )
    THEN
        RAISE EXCEPTION 'catalog shorthand must be expanded before publication' USING ERRCODE = '22023';
    END IF;

    v_default_bucket := p_source_document #>> '{credits,default_bucket}';

    IF v_default_bucket IS NOT NULL AND NOT COALESCE(
        p_source_document #> '{credits,buckets}', '{}'::jsonb
    ) ? v_default_bucket THEN
        RAISE EXCEPTION 'credits.default_bucket must select configured bucket' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(p_source_document #> '{credits,buckets}')
        GROUP BY (value->>'priority')::integer HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'credit bucket priorities must be unique' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM jsonb_each(v_plans) AS plan
        JOIN jsonb_each(p_source_document #> '{credits,buckets}') AS bucket
          ON (bucket.value->>'priority')::integer =
             (plan.value #>> '{credit_allowance,priority}')::integer
    ) THEN
        RAISE EXCEPTION 'credit allowance priority must not conflict with a bucket priority'
            USING ERRCODE = '22023';
    END IF;

    IF v_default_bucket IS NULL AND EXISTS (
        SELECT 1 FROM jsonb_each(v_plans) WHERE value #> '{credit_allowance,window}' IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'credit allowance requires credits.default_bucket' USING ERRCODE = '22023';
    END IF;

    -- An omitted rollout already defaults to immediate without an offer.
    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_plans) AS plan
        WHERE plan.value #>> '{evolution,default_rollout}' = 'next_renewal'
          AND NOT EXISTS (
              SELECT 1 FROM jsonb_each(p_source_document #> '{commerce,offers}') AS offer
              WHERE offer.value->>'type' = 'subscription' AND offer.value->>'plan' = plan.key
          )
    ) THEN
        RAISE EXCEPTION 'next_renewal default rollout requires a subscription offer' USING ERRCODE = '22023';
    END IF;

    PERFORM pg_advisory_xact_lock(
        hashtextextended(
            'bursar.tenant:'
            || bursar.require_tenant_id()::text
            || ':catalog.active',
            0
        )
    );

    v_digest := pg_catalog.sha256(convert_to(p_source_document::text, 'UTF8'));

    SELECT
        id,
        catalog_revisions.revision_no,
        catalog_revisions.status
    INTO v_revision, v_no, v_status
    FROM bursar.catalog_revisions
    WHERE yaml_schema_version = p_yaml_schema_version
      AND digest = v_digest
    FOR UPDATE;

    IF FOUND THEN
        IF p_activate THEN
            SELECT activated.status INTO v_status
            FROM bursar.activate_catalog_revision(v_no, p_rollout) AS activated;
        END IF;
        RETURN QUERY SELECT v_revision, v_no, v_status;
        RETURN;
    END IF;

    INSERT INTO bursar.catalog_revisions(
        yaml_schema_version,
        source_document,
        digest,
        status,
        label,
        published_at
    )
    VALUES (
        p_yaml_schema_version,
        p_source_document,
        v_digest,
        'published',
        p_label,
        clock_timestamp()
    )
    RETURNING id, catalog_revisions.revision_no, catalog_revisions.status
    INTO v_revision, v_no, v_status;

    INSERT INTO bursar.catalog_buckets(
        catalog_revision_id, bucket_key, priority, expiry_policy, is_default
    )
    SELECT
        v_revision,
        bucket_entry.key,
        (bucket_entry.value->>'priority')::integer,
        COALESCE(bucket_entry.value->'expiry', '{"type":"never"}'::jsonb),
        bucket_entry.key IS NOT DISTINCT FROM v_default_bucket
    FROM jsonb_each(p_source_document #> '{credits,buckets}') AS bucket_entry;

    -- The source schema checks the pricing shapes. Enforce key and size
    -- limits, then resolve every reference inside this revision only.
    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_operations) AS op
        WHERE NOT bursar.is_nonempty_bounded_text(op.key, 255)
           OR NOT bursar.is_bounded_json_object(op.value, 262144)
           OR octet_length((op.value->'measures')::text) > 65536
           OR octet_length((op.value->'dimensions')::text) > 65536
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: invalid operation key or size' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_cards) AS card
        WHERE NOT bursar.is_nonempty_bounded_text(card.key, 255)
           OR NOT bursar.is_bounded_json_object(card.value, 262144)
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: invalid rate card key or size' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_cards) AS card
        WHERE card.value->>'extends' IS NOT NULL AND NOT v_cards ? (card.value->>'extends')
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: unknown parent rate card' USING ERRCODE = '22023';
    END IF;

    -- Each card has one parent at most. Once parents are known, only a
    -- cycle can leave a card unreachable from every root.
    IF EXISTS (
        WITH RECURSIVE cards AS (
            SELECT key, value->>'extends' AS parent FROM jsonb_each(v_cards)
        ), rooted AS (
            SELECT key FROM cards WHERE parent IS NULL
            UNION ALL
            SELECT child.key FROM cards AS child JOIN rooted ON rooted.key = child.parent
        )
        SELECT key FROM cards EXCEPT SELECT key FROM rooted
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: rate-card inheritance cycle' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_cards) AS card
        CROSS JOIN LATERAL jsonb_object_keys(card.value->'operations') AS priced(operation_key)
        WHERE NOT v_operations ? priced.operation_key
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: rate card prices an unknown operation' USING ERRCODE = '22023';
    END IF;

    -- The revision already stores the full validated definitions. Limit
    -- each policy and program (including all its awards) before projection.
    IF EXISTS (
        SELECT 1 FROM jsonb_each(p_source_document #> '{credits,policies}')
        WHERE octet_length(value::text) > 262144
    ) OR EXISTS (
        SELECT 1 FROM jsonb_each(p_source_document #> '{credits,grant_programs}')
        WHERE octet_length(value::text) > 262144
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: oversized credit policy or grant program' USING ERRCODE = '22023';
    END IF;

    INSERT INTO bursar.catalog_credit_policies(
        catalog_revision_id,
        policy_key,
        policy_type,
        credit_limit
    )
    SELECT
        v_revision,
        policy_entry.key,
        policy_entry.value->>'type',
        CASE policy_entry.value->>'type'
            WHEN 'credit_line'
                THEN (policy_entry.value->>'limit')::numeric
        END
    FROM jsonb_each(p_source_document #> '{credits,policies}') AS policy_entry;

    INSERT INTO bursar.catalog_admission_policies(catalog_revision_id, policy_key, definition)
    SELECT v_revision, policy_entry.key, policy_entry.value
    FROM jsonb_each(p_source_document #> '{admission,policies}') AS policy_entry;

    INSERT INTO bursar.catalog_entitlement_features(catalog_revision_id, feature_key, definition)
    SELECT v_revision, feature.key, feature.value
    FROM jsonb_each(p_source_document #> '{entitlements,features}') AS feature;

    INSERT INTO bursar.catalog_plans(
        catalog_revision_id,
        plan_key,
        display_name,
        description,
        rate_card,
        allowed_operations,
        credit_policy_key,
        admission_policy_key,
        default_rollout,
        credit_allowance_amount,
        credit_allowance_priority,
        credit_allowance_bucket,
        credit_allowance_reset_unit,
        credit_allowance_reset_count,
        credit_allowance_reset_anchor,
        credit_allowance_reset_timezone,
        definition
    )
    SELECT
        v_revision,
        plan_entry.key,
        plan_entry.value->>'display_name',
        plan_entry.value->>'description',
        plan_entry.value->>'rate_card',
        ARRAY(
            SELECT jsonb_array_elements_text(
                CASE WHEN jsonb_typeof(plan_entry.value->'allowed_operations') = 'array'
                    THEN plan_entry.value->'allowed_operations' ELSE '[]'::jsonb END
            )
        ),
        plan_entry.value->>'credit_policy',
        plan_entry.value->>'admission_policy',
        COALESCE(
            plan_entry.value #>> '{evolution,default_rollout}',
            CASE WHEN EXISTS (
                SELECT 1
                FROM jsonb_each(p_source_document #> '{commerce,offers}') AS subscription_offer
                WHERE subscription_offer.value->>'type' = 'subscription'
                  AND subscription_offer.value->>'plan' = plan_entry.key
            )
            THEN 'next_renewal'
            ELSE 'immediate'
            END
        ),
        (plan_entry.value #>> '{credit_allowance,amount}')::numeric,
        (plan_entry.value #>> '{credit_allowance,priority}')::integer,
        CASE WHEN allowance.period IS NOT NULL THEN v_default_bucket END,
        COALESCE(
            allowance.period->>'unit',
            allowance.period #>> '{interval,unit}',
            allowance.period #>> '{duration,unit}'
        ),
        CASE WHEN allowance.period IS NOT NULL THEN COALESCE(
            (allowance.period->>'count')::integer,
            (allowance.period #>> '{interval,count}')::integer,
            (allowance.period #>> '{duration,count}')::integer,
            1
        ) END,
        allowance.period->>'type',
        CASE WHEN allowance.period IS NOT NULL THEN COALESCE(allowance.period->>'timezone', 'UTC') END,
        plan_entry.value
    FROM jsonb_each(v_plans) AS plan_entry
    CROSS JOIN LATERAL (SELECT plan_entry.value #> '{credit_allowance,window}' AS period) AS allowance;

    INSERT INTO bursar.catalog_plan_features(catalog_revision_id, plan_key, feature_key, feature_value)
    SELECT v_revision, plan_entry.key, feature_entry.key, feature_entry.value
    FROM jsonb_each(v_plans) AS plan_entry
    CROSS JOIN LATERAL jsonb_each(plan_entry.value->'features') AS feature_entry;

    INSERT INTO bursar.catalog_plan_quotas(
        catalog_revision_id,
        plan_key,
        quota_key,
        operation_key,
        measure_key,
        quota_limit,
        window_policy,
        enforcement,
        emit_at_percent,
        definition
    )
    SELECT
        v_revision,
        plan_entry.key,
        quota_entry.key,
        quota_entry.value->>'operation',
        quota_entry.value->>'measure',
        (quota_entry.value->>'limit')::numeric,
        quota_entry.value->'window',
        quota_entry.value->>'enforcement',
        ARRAY(SELECT value::integer FROM jsonb_array_elements_text(quota_entry.value->'emit_at_percent')),
        quota_entry.value
    FROM jsonb_each(v_plans) AS plan_entry
    CROSS JOIN LATERAL jsonb_each(plan_entry.value->'quotas') AS quota_entry;

    INSERT INTO bursar.catalog_grant_programs(
        catalog_revision_id,
        program_key,
        trigger_type,
        availability,
        eligibility,
        max_awards_per_subject,
        idempotency_scope
    )
    SELECT
        v_revision,
        program_entry.key,
        program_entry.value->>'trigger',
        NULLIF(program_entry.value->'availability', 'null'::jsonb),
        COALESCE(program_entry.value->'eligibility', '{}'::jsonb),
        COALESCE((program_entry.value->>'max_awards_per_subject')::integer, 1),
        COALESCE(program_entry.value->>'idempotency_scope', 'subject')
    FROM jsonb_each(p_source_document #> '{credits,grant_programs}') AS program_entry;

    INSERT INTO bursar.catalog_grant_awards(
        catalog_revision_id,
        grant_program_id,
        award_index,
        recipient,
        amount,
        bucket_key,
        expiry_policy
    )
    SELECT
        v_revision,
        program.id,
        award.ordinality::integer - 1,
        COALESCE(award.value->>'recipient', 'subject'),
        (award.value->>'amount')::numeric,
        award.value->>'bucket',
        NULLIF(award.value->'expiry', 'null'::jsonb)
    FROM jsonb_each(p_source_document #> '{credits,grant_programs}') AS program_entry
    JOIN bursar.catalog_grant_programs AS program
      ON program.catalog_revision_id = v_revision
     AND program.program_key = program_entry.key
    CROSS JOIN LATERAL jsonb_array_elements(
        program_entry.value->'awards'
    ) WITH ORDINALITY AS award(value, ordinality);

    INSERT INTO bursar.catalog_offers(
        catalog_revision_id,
        offer_key,
        display_name,
        description,
        sort_order,
        availability,
        amount_minor,
        currency,
        tax_behavior,
        plan_key,
        billing_unit,
        billing_count,
        trial_policy,
        cycle_grant_amount,
        cycle_grant_bucket_key,
        cycle_grant_renewal,
        cycle_grant_expiry_policy,
        definition
    )
    SELECT
        v_revision,
        offer_entry.key,
        offer_entry.value->>'display_name',
        offer_entry.value->>'description',
        COALESCE((offer_entry.value->>'sort_order')::integer, 0),
        NULLIF(offer_entry.value->'availability', 'null'::jsonb),
        (offer_entry.value #>> '{price,amount_minor}')::bigint,
        upper(offer_entry.value #>> '{price,currency}'),
        COALESCE(offer_entry.value #>> '{price,tax_behavior}', 'unspecified'),
        offer_entry.value->>'plan',
        offer_entry.value #>> '{billing_interval,unit}',
        COALESCE((offer_entry.value #>> '{billing_interval,count}')::integer, 1),
        NULLIF(offer_entry.value->'trial', 'null'::jsonb),
        (offer_entry.value #>> '{cycle_grant,amount}')::numeric,
        offer_entry.value #>> '{cycle_grant,bucket}',
        offer_entry.value #>> '{cycle_grant,renewal}',
        offer_entry.value #> '{cycle_grant,expiry}',
        offer_entry.value
    FROM jsonb_each(p_source_document #> '{commerce,offers}') AS offer_entry
    WHERE offer_entry.value->>'type' = 'subscription';

    INSERT INTO bursar.catalog_topups(
        catalog_revision_id,
        topup_key,
        display_name,
        description,
        sort_order,
        availability,
        amount_minor,
        currency,
        tax_behavior,
        credits_per_unit,
        bucket_key,
        min_quantity,
        max_quantity,
        default_quantity,
        expiry_policy,
        lot_behavior,
        definition
    )
    SELECT
        v_revision,
        offer_entry.key,
        offer_entry.value->>'display_name',
        offer_entry.value->>'description',
        COALESCE((offer_entry.value->>'sort_order')::integer, 0),
        NULLIF(offer_entry.value->'availability', 'null'::jsonb),
        (offer_entry.value #>> '{price,amount_minor}')::bigint,
        upper(offer_entry.value #>> '{price,currency}'),
        COALESCE(offer_entry.value #>> '{price,tax_behavior}', 'unspecified'),
        (offer_entry.value->>'credits_per_unit')::numeric,
        offer_entry.value->>'bucket',
        COALESCE((offer_entry.value #>> '{quantity,minimum}')::integer, 1),
        COALESCE((offer_entry.value #>> '{quantity,maximum}')::integer, 1),
        COALESCE((offer_entry.value #>> '{quantity,default}')::integer, 1),
        NULLIF(offer_entry.value->'expiry', 'null'::jsonb),
        COALESCE(offer_entry.value->>'lot_behavior', 'separate_lots'),
        offer_entry.value
    FROM jsonb_each(p_source_document #> '{commerce,offers}') AS offer_entry
    WHERE offer_entry.value->>'type' = 'topup';

    INSERT INTO bursar.catalog_provider_refs(
        catalog_revision_id,
        provider,
        provider_environment,
        lookup_type,
        lookup_value,
        object_type,
        object_key
    )
    SELECT
        v_revision,
        provider_entry.key,
        binding.key,
        CASE provider_entry.value->>'type'
            WHEN 'stripe_price' THEN 'price_id'
            WHEN 'paddle_price' THEN 'price_id'
            WHEN 'dodo_product' THEN 'product_id'
            WHEN 'custom_object'
                THEN provider_entry.value->>'object_kind'
        END,
        binding.value,
        CASE offer_entry.value->>'type'
            WHEN 'subscription' THEN 'offer'
            ELSE 'topup'
        END,
        offer_entry.key
    FROM jsonb_each(p_source_document #> '{commerce,offers}') AS offer_entry
    CROSS JOIN LATERAL jsonb_each(offer_entry.value->'providers') AS provider_entry
    CROSS JOIN LATERAL jsonb_each_text(CASE provider_entry.value->>'type'
        WHEN 'stripe_price' THEN provider_entry.value->'price_id'
        WHEN 'paddle_price' THEN provider_entry.value->'price_id'
        WHEN 'dodo_product' THEN provider_entry.value->'product_id'
        WHEN 'custom_object' THEN provider_entry.value->'external_id'
    END) AS binding(key, value);

    IF v_recharge IS NOT NULL THEN
        v_eligible_topups := ARRAY(SELECT jsonb_array_elements_text(v_recharge->'eligible_topups'));
        INSERT INTO bursar.catalog_auto_recharge_policies(
            catalog_revision_id,
            eligible_topup_keys,
            default_topup_key,
            quantity_min,
            quantity_max,
            quantity,
            balance_min,
            balance_max,
            balance_below,
            rearm_above,
            max_purchases,
            max_charge_minor,
            cooldown_seconds,
            max_consecutive_failures,
            failure_action,
            period_unit,
            period_count,
            period_anchor,
            period_timezone,
            definition
        )
        VALUES (
            v_revision,
            v_eligible_topups,
            v_eligible_topups[1],
            (v_recharge #>> '{quantity,minimum}')::integer,
            (v_recharge #>> '{quantity,maximum}')::integer,
            (v_recharge #>> '{quantity,default}')::integer,
            (v_recharge #>> '{balance_below,minimum}')::numeric,
            (v_recharge #>> '{balance_below,maximum}')::numeric,
            (v_recharge #>> '{balance_below,default}')::numeric,
            (v_recharge->>'rearm_above')::numeric,
            (v_recharge #>> '{limits,max_purchases}')::integer,
            COALESCE(
                (v_recharge #>> '{limits,max_charge_minor}')::bigint,
                (SELECT max(amount_minor * max_quantity)
                 FROM bursar.catalog_topups
                 WHERE catalog_revision_id = v_revision
                   AND topup_key = ANY(v_eligible_topups))
            ),
            COALESCE(
                (v_recharge #>> '{limits,cooldown,count}')::integer *
                CASE v_recharge #>> '{limits,cooldown,unit}'
                    WHEN 'second' THEN 1
                    WHEN 'minute' THEN 60
                    WHEN 'hour' THEN 3600
                    WHEN 'day' THEN 86400
                    WHEN 'week' THEN 604800
                END,
                1
            ),
            COALESCE((v_recharge #>> '{limits,max_consecutive_failures}')::integer, 3),
            COALESCE(v_recharge #>> '{limits,failure_action}', 'pause'),
            COALESCE(v_recharge #>> '{limits,window,unit}', v_recharge #>> '{limits,window,duration,unit}'),
            COALESCE(
                (v_recharge #>> '{limits,window,count}')::integer,
                (v_recharge #>> '{limits,window,duration,count}')::integer,
                1
            ),
            v_recharge #>> '{limits,window,type}',
            COALESCE(v_recharge #>> '{limits,window,timezone}', 'UTC'),
            v_recharge
        );
    END IF;

    IF p_activate THEN
        SELECT activated.status INTO v_status
        FROM bursar.activate_catalog_revision(v_no, p_rollout) AS activated;
    END IF;

    RETURN QUERY
    SELECT v_revision, v_no, v_status;
EXCEPTION
    WHEN invalid_text_representation
       OR numeric_value_out_of_range
       OR not_null_violation
       OR check_violation
       OR foreign_key_violation
    THEN
        RAISE EXCEPTION 'invalid_catalog: %', SQLERRM
            USING ERRCODE = '22023';
END
$$;

RESET ROLE;
REVOKE CREATE ON SCHEMA bursar FROM bursar_runtime;
