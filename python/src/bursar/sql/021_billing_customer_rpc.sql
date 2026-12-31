-- Migration: 021_billing_customer_rpc.sql
-- Purpose: Define provider customer, subscription, grace, and payment upserts.
-- Depends on: Billing identity tables, catalog offers, and entitlement-source state.
-- Security: SECURITY DEFINER mutations bind provider records to the current tenant
--   and environment, reject stale updates, and prevent cross-subject reassignment.

-- === Provider customer and subscription truth ===

-- Upsert a customer by tenant, environment, and provider identity without moving
-- an existing provider customer between subjects.

CREATE FUNCTION bursar.upsert_billing_customer(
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

-- Reconcile one provider subscription using provider-update ordering, immutable
-- subject identity, replaceable customer context, catalog, and grace invariants.
-- A settled receipt may supersede a previously reconciled failure for that
-- same receipt at the same provider timestamp.
CREATE FUNCTION bursar.is_settled_subscription_receipt(
    p_subscription_id uuid,
    p_billing_event_id uuid
)
RETURNS boolean
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT EXISTS (
        SELECT 1
        FROM bursar.billing_subscriptions AS subscription
        JOIN bursar.billing_events AS previous
          ON previous.tenant_id = subscription.tenant_id
         AND previous.id = subscription.entitlement_billing_event_id
        JOIN bursar.billing_events AS current_event
          ON current_event.tenant_id = subscription.tenant_id
         AND current_event.id = p_billing_event_id
        WHERE subscription.tenant_id = bursar.require_tenant_id()
          AND subscription.id = p_subscription_id
          AND subscription.entitlement_provider_updated_at = subscription.provider_updated_at
          AND previous.provider = subscription.provider
          AND current_event.provider = subscription.provider
          AND previous.provider_environment = subscription.provider_environment
          AND current_event.provider_environment = subscription.provider_environment
          AND (previous.subject_id IS NULL OR previous.subject_id = subscription.subject_id)
          AND (current_event.subject_id IS NULL OR current_event.subject_id = subscription.subject_id)
          AND previous.event_type IN ('payment.failed', 'invoice.payment_failed')
          AND previous.status = 'completed'
          AND current_event.event_type IN ('payment.succeeded', 'invoice.paid')
          AND current_event.status = 'processing'
          AND current_event.claim_expires_at > clock_timestamp()
          AND previous.settlement_reference IS NOT NULL
          AND previous.settlement_reference = current_event.settlement_reference
    )
$$;

CREATE FUNCTION bursar.upsert_billing_subscription(
    p_subject_id uuid,
    p_provider text,
    p_provider_subscription_id text,
    p_provider_customer_id text,
    p_offer_id uuid,
    p_status bursar.billing_subscription_status,
    p_current_period_start timestamptz,
    p_current_period_end timestamptz,
    p_cancel_at_period_end boolean,
    p_metadata jsonb,
    p_trial_end timestamptz,
    p_cancel_at timestamptz,
    p_ended_at timestamptz,
    p_provider_updated_at timestamptz,
    p_grace_ends_at timestamptz,
    p_billing_event_id uuid DEFAULT NULL,
    p_offer_key text DEFAULT NULL
)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_pseudonymized boolean;
    v_id uuid;
    v_revision uuid;
    v_environment text := bursar.current_provider_environment();
    v_effective_ended_at timestamptz;
    v_existing bursar.billing_subscriptions;
    v_expiry timestamptz;
    v_lot record;
    v_metadata jsonb;
BEGIN
    IF p_subject_id IS NULL
       OR p_status IS NULL
       OR p_cancel_at_period_end IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(
           p_provider_subscription_id,
           255
       )
       OR (
           p_provider_customer_id IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(
               p_provider_customer_id,
               255
           )
       )
       OR pg_catalog.isfinite(p_provider_updated_at) IS NOT TRUE
       OR (
           NOT pg_catalog.isfinite(p_current_period_start)
       )
       OR (
           NOT pg_catalog.isfinite(p_current_period_end)
       )
       OR (
           NOT pg_catalog.isfinite(p_trial_end)
       )
       OR (
           NOT pg_catalog.isfinite(p_cancel_at)
       )
       OR (
           NOT pg_catalog.isfinite(p_ended_at)
       )
       OR (
           NOT pg_catalog.isfinite(p_grace_ends_at)
       )
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           16384
       )
       OR (p_status <> 'past_due' AND p_grace_ends_at IS NOT NULL)
    THEN
        RAISE EXCEPTION 'invalid billing subscription' USING ERRCODE='22023';
    END IF;

    v_effective_ended_at := COALESCE(
        p_ended_at,
        CASE
            WHEN p_status IN (
                'incomplete_expired',
                'canceled',
                'expired'
            )
            THEN p_provider_updated_at
        END
    );

    v_pseudonymized := (bursar.lock_subject(p_subject_id)).pseudonymized_at IS NOT NULL;

    -- Serialize subscription expiry changes with account debits and grants.
    PERFORM 1
    FROM bursar.credit_accounts
    WHERE subject_id = p_subject_id
      AND account_kind = 'personal'
    FOR UPDATE;

    -- Resolve omitted provider fields under the same locks as the upsert.
    -- A stored offer pins its catalog revision even after the active one changes.
    IF p_offer_id IS NULL OR p_provider_customer_id IS NULL OR p_billing_event_id IS NOT NULL THEN
        SELECT * INTO v_existing
        FROM bursar.billing_subscriptions
        WHERE provider = p_provider
          AND provider_environment = v_environment
          AND provider_subscription_id = p_provider_subscription_id
        FOR UPDATE;
        IF FOUND AND v_existing.subject_id <> p_subject_id THEN
            RAISE EXCEPTION 'subscription identity conflict' USING ERRCODE = '23505';
        END IF;
        p_provider_customer_id := COALESCE(p_provider_customer_id, v_existing.provider_customer_id);
        p_offer_id := COALESCE(p_offer_id, v_existing.offer_id);
    END IF;

    IF p_offer_id IS NULL THEN
        SELECT offer.id, offer.catalog_revision_id INTO p_offer_id, v_revision
        FROM bursar.catalog_offers AS offer
        JOIN bursar.catalog_revisions AS revision ON revision.id = offer.catalog_revision_id
        WHERE offer.offer_key = p_offer_key AND revision.status = 'active';
    ELSIF p_offer_id = v_existing.offer_id THEN
        v_revision := v_existing.catalog_revision_id;
    ELSE
        SELECT catalog_revision_id INTO v_revision
        FROM bursar.catalog_offers WHERE id = p_offer_id;
    END IF;
    IF v_revision IS NULL THEN
        RAISE EXCEPTION 'invalid billing subscription offer' USING ERRCODE = '22023';
    END IF;

    -- The subject lock serializes competing webhook upserts. Return a distinct
    -- non-error result so callers can record the conflict inside a transaction
    -- without leaving that transaction aborted by a uniqueness exception.
    IF p_status IN ('active', 'trialing', 'past_due', 'incomplete') AND EXISTS (
        SELECT 1 FROM bursar.billing_events AS event
        WHERE event.id = p_billing_event_id
          AND event.provider = p_provider
          AND event.provider_environment = v_environment
          AND event.event_type IN ('subscription.created', 'checkout.completed')
    ) AND v_existing.id IS NULL AND EXISTS (
        SELECT 1 FROM bursar.billing_subscriptions AS other
        WHERE other.subject_id = p_subject_id
          AND other.provider = p_provider
          AND other.provider_environment = v_environment
          AND other.provider_subscription_id <> p_provider_subscription_id
          AND other.status IN ('active', 'trialing', 'past_due', 'incomplete')
    ) THEN
        RETURN NULL;
    END IF;

    v_metadata := CASE
        WHEN v_pseudonymized THEN '{}'::jsonb
        ELSE COALESCE(p_metadata, '{}'::jsonb)
    END;

    INSERT INTO bursar.billing_subscriptions(
        subject_id,provider,provider_subscription_id,provider_customer_id,
        provider_environment,offer_id,catalog_revision_id,status,
        current_period_start,current_period_end,trial_end,cancel_at,
        cancel_at_period_end,ended_at,grace_ends_at,provider_updated_at,
        status_changed_at,metadata
    )
    VALUES (
        p_subject_id,p_provider,p_provider_subscription_id,p_provider_customer_id,
        v_environment,p_offer_id,v_revision,p_status,p_current_period_start,p_current_period_end,
        p_trial_end,p_cancel_at,p_cancel_at_period_end,v_effective_ended_at,
        p_grace_ends_at,p_provider_updated_at,p_provider_updated_at,
        v_metadata
    )
    ON CONFLICT (
        tenant_id,
        provider,
        provider_environment,
        provider_subscription_id
    ) DO UPDATE
    SET provider_customer_id=EXCLUDED.provider_customer_id,
        offer_id=EXCLUDED.offer_id,
        catalog_revision_id=EXCLUDED.catalog_revision_id,
        status=EXCLUDED.status,
        current_period_start=EXCLUDED.current_period_start,
        current_period_end=EXCLUDED.current_period_end,
        trial_end=EXCLUDED.trial_end,
        cancel_at=EXCLUDED.cancel_at,
        cancel_at_period_end=EXCLUDED.cancel_at_period_end,
        ended_at=EXCLUDED.ended_at,
        grace_expired_at=CASE
            WHEN EXCLUDED.status = 'past_due'
             AND COALESCE(
                 EXCLUDED.grace_ends_at,
                 billing_subscriptions.grace_ends_at
             ) IS NOT DISTINCT FROM billing_subscriptions.grace_ends_at
            THEN billing_subscriptions.grace_expired_at
            ELSE NULL
        END,
        grace_ends_at=CASE
            WHEN EXCLUDED.status = 'past_due'
            THEN COALESCE(
                EXCLUDED.grace_ends_at,
                billing_subscriptions.grace_ends_at
            )
            ELSE NULL
        END,
        -- Keep the latest provider timestamp as the ordering watermark even
        -- when a matching settled receipt arrives with an earlier timestamp.
        provider_updated_at=GREATEST(
            billing_subscriptions.provider_updated_at, EXCLUDED.provider_updated_at
        ),
        metadata=EXCLUDED.metadata,
        status_changed_at=CASE
            WHEN billing_subscriptions.status IS DISTINCT FROM EXCLUDED.status
                THEN GREATEST(
                    billing_subscriptions.provider_updated_at, EXCLUDED.provider_updated_at
                )
            ELSE billing_subscriptions.status_changed_at
        END
    WHERE billing_subscriptions.subject_id=EXCLUDED.subject_id
      AND (
          EXCLUDED.provider_updated_at > billing_subscriptions.provider_updated_at
          OR (
              EXCLUDED.provider_updated_at <= billing_subscriptions.provider_updated_at
              AND billing_subscriptions.status = 'past_due'
              AND EXCLUDED.status = 'active'
              AND bursar.is_settled_subscription_receipt(
                  billing_subscriptions.id, p_billing_event_id
              )
          )
      )
    RETURNING * INTO v_existing;

    IF NOT FOUND THEN
        SELECT *
        INTO v_existing
        FROM bursar.billing_subscriptions
        WHERE provider = p_provider
          AND provider_environment = v_environment
          AND provider_subscription_id = p_provider_subscription_id;

        IF NOT FOUND
           OR v_existing.subject_id <> p_subject_id
        THEN
            RAISE EXCEPTION 'subscription identity conflict'
                USING ERRCODE='23505';
        END IF;

        IF v_existing.provider_updated_at = p_provider_updated_at
           AND ROW(
               v_existing.provider_customer_id,
               v_existing.offer_id,
               v_existing.status,
               v_existing.current_period_start,
               v_existing.current_period_end,
               v_existing.trial_end,
               v_existing.cancel_at,
               v_existing.cancel_at_period_end,
               v_existing.ended_at,
               v_existing.grace_ends_at,
               v_existing.metadata
           ) IS DISTINCT FROM ROW(
               p_provider_customer_id,
               p_offer_id,
               p_status,
               p_current_period_start,
               p_current_period_end,
               p_trial_end,
               p_cancel_at,
               p_cancel_at_period_end,
               v_effective_ended_at,
               CASE
                   WHEN p_status = 'past_due'
                   THEN COALESCE(p_grace_ends_at, v_existing.grace_ends_at)
               END,
               v_metadata
           )
        THEN
            RAISE EXCEPTION
                'conflicting subscription state at provider timestamp'
                USING ERRCODE='23514';
        END IF;
    END IF;
    v_id := v_existing.id;

    v_expiry := COALESCE(
        v_existing.ended_at,
        v_existing.cancel_at,
        CASE
            WHEN v_existing.cancel_at_period_end
            THEN v_existing.current_period_end
        END
    );

    PERFORM set_config('bursar.mutation_context', 'internal', true);

    UPDATE bursar.credit_lots AS lot
    SET expires_at = v_expiry
    FROM bursar.billing_credit_grants AS credit_grant
    WHERE credit_grant.subscription_id = v_id
      AND lot.source_type = 'subscription_cycle'
      AND lot.source_entry_id = credit_grant.ledger_entry_id
      AND lot.expiry_policy_snapshot->>'type' = 'subscription_end'
      AND lot.consumed < lot.granted
      AND lot.expires_at IS DISTINCT FROM v_expiry;

    IF v_expiry IS NOT NULL AND v_expiry <= clock_timestamp() THEN
        FOR v_lot IN
            SELECT lot.id, lot.granted - lot.consumed AS amount
            FROM bursar.credit_lots AS lot
            JOIN bursar.billing_credit_grants AS credit_grant
              ON credit_grant.ledger_entry_id = lot.source_entry_id
             AND credit_grant.subscription_id = v_id
            WHERE lot.source_type = 'subscription_cycle'
              AND lot.expiry_policy_snapshot->>'type' = 'subscription_end'
              AND lot.consumed < lot.granted
              AND lot.expires_at <= clock_timestamp()
            ORDER BY lot.id
            FOR UPDATE OF lot
        LOOP
            PERFORM bursar.targeted_lot_debit(
                v_lot.id,
                'expiry',
                v_lot.amount,
                'subscription_end:' || v_id::text || ':' || v_lot.id::text
            );
        END LOOP;
    END IF;

    RETURN v_id;
END $$;

-- === Subscription grace lifecycle ===

-- The two subscription readers share this projection. Keep internal
-- reconciliation markers and entitlement decisions off the SDK surface.
CREATE VIEW bursar.subscription_details AS
SELECT
    id,
    subject_id,
    provider,
    provider_subscription_id,
    provider_customer_id,
    offer_id,
    catalog_revision_id,
    status,
    current_period_start,
    current_period_end,
    trial_end,
    cancel_at,
    cancel_at_period_end,
    ended_at,
    grace_ends_at,
    grace_expired_at,
    provider_updated_at,
    metadata,
    created_at
FROM bursar.billing_subscriptions;

-- List a bounded batch of expired subscriptions in this tenant and environment.
CREATE FUNCTION bursar.list_expired_grace_subscriptions(
    p_as_of timestamptz DEFAULT now(),
    p_limit integer DEFAULT 100
)
RETURNS SETOF bursar.subscription_details
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT subscription.*
    FROM bursar.subscription_details AS subscription
    WHERE subscription.status = 'past_due'
      AND pg_catalog.isfinite(COALESCE(p_as_of, now()))
      AND subscription.grace_ends_at IS NOT NULL
      AND subscription.grace_ends_at <= COALESCE(p_as_of, now())
      AND subscription.grace_expired_at IS NULL
    ORDER BY subscription.grace_ends_at, subscription.id
    LIMIT LEAST(GREATEST(COALESCE(p_limit, 100), 1), 1000)
$$;

-- === Provider payment truth ===

-- Upsert provider payment truth with immutable subject/currency/purpose identity
-- and monotonic provider timestamps for replay-safe webhook handling.
CREATE FUNCTION bursar.upsert_billing_payment(
    p_subject_id uuid,
    p_provider text,
    p_provider_payment_id text,
    p_amount_minor bigint,
    p_tax_minor bigint,
    p_currency text,
    p_purpose text,
    p_status bursar.billing_payment_status,
    p_provider_updated_at timestamptz,
    p_provider_invoice_id text,
    p_metadata jsonb,
    p_topup_id uuid DEFAULT NULL,
    p_billing_event_id uuid DEFAULT NULL
)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_pseudonymized boolean;
    v_id uuid;
    v_environment text := bursar.current_provider_environment();
    v_existing bursar.billing_payments;
    v_metadata jsonb;
    v_payment_success_event boolean;
BEGIN
    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_provider_payment_id, 255)
       OR NOT bursar.is_nonnegative_safe_integer(p_amount_minor)
       OR NOT bursar.is_nonnegative_safe_integer(p_tax_minor)
       OR p_currency IS NULL
       OR p_currency !~ '^[A-Z]{3}$'
       OR p_purpose IS NULL
       OR p_purpose NOT IN ('subscription', 'credit_topup')
       OR p_status IS NULL
       OR pg_catalog.isfinite(p_provider_updated_at) IS NOT TRUE
       OR (p_provider_invoice_id IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(
               p_provider_invoice_id,
               255
           ))
       OR NOT bursar.is_bounded_json_object(p_metadata, 16384)
       OR (p_topup_id IS NOT NULL AND (p_purpose <> 'credit_topup' OR NOT EXISTS (
           SELECT 1 FROM bursar.catalog_topups AS topup
           WHERE topup.id = p_topup_id
       )))
    THEN
        RAISE EXCEPTION 'invalid billing payment' USING ERRCODE='22023';
    END IF;

    v_pseudonymized := (bursar.lock_subject(p_subject_id)).pseudonymized_at IS NOT NULL;

    v_metadata := CASE
        WHEN v_pseudonymized THEN '{}'::jsonb
        ELSE p_metadata
    END;

    -- Earlier Dodo SDKs stored provider metadata and different decimal
    -- spellings on settled top-ups. Preserve that projection for the same
    -- catalog quantity; the immutable financial checks below still apply.
    IF p_provider = 'dodo' AND p_purpose = 'credit_topup'
       AND p_status = 'succeeded' AND p_topup_id IS NOT NULL
       AND v_pseudonymized IS NOT TRUE
    THEN
        SELECT * INTO v_existing FROM bursar.billing_payments
        WHERE tenant_id = bursar.require_tenant_id()
          AND provider = p_provider
          AND provider_environment = v_environment
          AND provider_payment_id = p_provider_payment_id;
        IF FOUND AND v_existing.subject_id = p_subject_id
           AND v_existing.purpose = 'credit_topup'
           AND v_existing.status = 'succeeded'
           AND v_existing.topup_id = p_topup_id
           AND v_existing.metadata->>'credits_per_unit' ~ '^\d+(\.\d+)?$'
           AND v_metadata->>'credits_per_unit' ~ '^\d+(\.\d+)?$'
        THEN
            IF (v_existing.metadata->>'credits_per_unit')::numeric =
               (v_metadata->>'credits_per_unit')::numeric
            THEN
                v_metadata := v_existing.metadata;
            END IF;
        END IF;
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM bursar.billing_events AS event
        WHERE event.tenant_id = bursar.require_tenant_id()
          AND event.id = p_billing_event_id
          AND event.provider = p_provider
          AND event.provider_environment = v_environment
          AND (event.subject_id IS NULL OR event.subject_id = p_subject_id)
          AND event.event_type = 'payment.succeeded'
          AND event.status = 'processing'
          AND event.claim_expires_at > clock_timestamp()
          AND event.settlement_reference = 'payment:' || p_provider_payment_id
    ) INTO v_payment_success_event;

    INSERT INTO bursar.billing_payments(
        subject_id,provider,provider_environment,provider_payment_id,provider_invoice_id,
        amount_minor,tax_minor,currency,purpose,status,provider_updated_at,status_changed_at,
        metadata,topup_id
    )
    VALUES (
        p_subject_id,p_provider,v_environment,p_provider_payment_id,p_provider_invoice_id,
        p_amount_minor,p_tax_minor,p_currency,p_purpose,p_status,p_provider_updated_at,
        p_provider_updated_at,v_metadata,p_topup_id
    )
    ON CONFLICT (
        tenant_id,
        provider,
        provider_environment,
        provider_payment_id
    ) DO UPDATE
    SET topup_id=COALESCE(billing_payments.topup_id, EXCLUDED.topup_id),
        status=EXCLUDED.status,
        tax_minor=EXCLUDED.tax_minor,
        provider_invoice_id=COALESCE(
            EXCLUDED.provider_invoice_id,
            billing_payments.provider_invoice_id
        ),
        metadata=EXCLUDED.metadata,
        provider_updated_at=GREATEST(
            billing_payments.provider_updated_at, EXCLUDED.provider_updated_at
        ),
        status_changed_at=CASE
            WHEN billing_payments.status IS DISTINCT FROM EXCLUDED.status
                THEN GREATEST(
                    billing_payments.provider_updated_at, EXCLUDED.provider_updated_at
                )
            ELSE billing_payments.status_changed_at
        END
    WHERE billing_payments.subject_id=EXCLUDED.subject_id
      AND billing_payments.amount_minor=EXCLUDED.amount_minor
      AND billing_payments.currency=EXCLUDED.currency
      AND billing_payments.purpose=EXCLUDED.purpose
      AND (
          billing_payments.provider_invoice_id IS NULL
          OR EXCLUDED.provider_invoice_id IS NULL
          OR billing_payments.provider_invoice_id=EXCLUDED.provider_invoice_id
      )
      AND (billing_payments.topup_id IS NULL OR EXCLUDED.topup_id IS NULL
           OR billing_payments.topup_id = EXCLUDED.topup_id)
      AND NOT (
          billing_payments.status IN (
              'succeeded', 'partially_refunded', 'refunded', 'disputed'
          )
          AND EXCLUDED.status IN ('pending', 'requires_action', 'failed', 'canceled')
      )
      AND NOT (
          v_payment_success_event
          AND EXCLUDED.status = 'succeeded'
          AND billing_payments.status IN ('partially_refunded', 'refunded', 'disputed')
      )
      AND (EXCLUDED.provider_updated_at > billing_payments.provider_updated_at
           OR (EXCLUDED.provider_updated_at <= billing_payments.provider_updated_at
               AND EXCLUDED.status = 'succeeded' AND billing_payments.status = 'failed')
           OR (EXCLUDED.provider_updated_at = billing_payments.provider_updated_at
               AND billing_payments.topup_id IS NULL AND EXCLUDED.topup_id IS NOT NULL
               AND billing_payments.status = EXCLUDED.status
               AND billing_payments.tax_minor = EXCLUDED.tax_minor
               AND billing_payments.metadata = EXCLUDED.metadata))
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        SELECT *
        INTO v_existing
        FROM bursar.billing_payments
        WHERE provider = p_provider
          AND provider_environment = v_environment
          AND provider_payment_id = p_provider_payment_id;

        IF NOT FOUND
           OR ROW(
               v_existing.subject_id,
               v_existing.amount_minor,
               v_existing.currency,
               v_existing.purpose,
               CASE WHEN v_existing.topup_id IS NOT NULL AND p_topup_id IS NOT NULL THEN v_existing.topup_id END,
               CASE
                   WHEN v_existing.provider_invoice_id IS NOT NULL
                        AND p_provider_invoice_id IS NOT NULL
                   THEN v_existing.provider_invoice_id
               END
           ) IS DISTINCT FROM ROW(
               p_subject_id,
               p_amount_minor,
               p_currency,
               p_purpose,
               CASE WHEN v_existing.topup_id IS NOT NULL AND p_topup_id IS NOT NULL THEN p_topup_id END,
               CASE
                   WHEN v_existing.provider_invoice_id IS NOT NULL
                        AND p_provider_invoice_id IS NOT NULL
                   THEN p_provider_invoice_id
               END
           )
        THEN
            RAISE EXCEPTION 'payment identity conflict' USING ERRCODE='23505';
        END IF;

        IF v_existing.provider_updated_at = p_provider_updated_at
           AND NOT (
               v_existing.status IN (
                   'succeeded', 'partially_refunded', 'refunded', 'disputed'
               )
               AND p_status IN ('pending', 'requires_action', 'failed', 'canceled')
           )
           AND NOT (
               v_payment_success_event
               AND p_status = 'succeeded'
               AND v_existing.status IN ('partially_refunded', 'refunded', 'disputed')
           )
           AND ROW(
               v_existing.tax_minor,
               v_existing.status,
               v_existing.metadata,
               v_existing.provider_invoice_id
           ) IS DISTINCT FROM ROW(
               p_tax_minor,
               p_status,
               v_metadata,
               COALESCE(p_provider_invoice_id, v_existing.provider_invoice_id)
           )
        THEN
            RAISE EXCEPTION
                'conflicting payment state at provider timestamp'
                USING ERRCODE='23514';
        END IF;

        v_id := v_existing.id;
    END IF;

    RETURN v_id;

END $$;

-- Reserve a single external checkout dispatch for an open intent.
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

-- Match a verified provider session to its original checkout.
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

COMMENT ON FUNCTION bursar.claim_checkout_dispatch(uuid)
IS 'Atomically reserve one external checkout creation for an open intent in this tenant and environment.';
COMMENT ON FUNCTION bursar.checkout_session_matches(uuid, uuid, text, text)
IS 'Verify the provider, account and original checkout session without exposing the checkout URL.';
