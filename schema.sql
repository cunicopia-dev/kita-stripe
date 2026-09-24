-- kita-stripe schema (Postgres 13+)
--
-- __KITA_SCHEMA__ is a placeholder substituted at apply time
-- (see scripts/apply-schema.sh, env KITA_DB_SCHEMA, default "app").
-- Every statement is idempotent: safe to re-run, safe on top of kita-db.
--
-- Three tables:
--   kita_webhook_claims        idempotency ledger, one row per Stripe event
--   kita_stripe_subscriptions  current state per subscription; the product
--                              reads this to answer "is this customer paying?"
--   kita_stripe_disputes       one row per dispute; policy stays in the product
--
-- Overlap with kita-db: kita-db migrations/05_api_platform.sql also defines
-- app.kita_webhook_claims with the same columns. This file creates the table
-- only if it is missing and then adds the one column kita-stripe needs
-- (attempts). kita-db's cleanup_old_webhook_claims() keeps working.
-- kita-db's kita_users.billing_* columns and kita_subscription_transactions
-- are NOT written by kita-stripe; sync them from a hook if the product uses
-- them (see README "Reconciling with kita-db").

-- ============================================================================
-- kita_webhook_claims: claim-before-process idempotency
-- ============================================================================
CREATE TABLE IF NOT EXISTS __KITA_SCHEMA__.kita_webhook_claims (
    event_id       VARCHAR(255) PRIMARY KEY,              -- evt_...
    event_type     VARCHAR(100) NOT NULL,
    provider       VARCHAR(50)  NOT NULL,                 -- 'stripe'
    claimed_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    completed_at   TIMESTAMPTZ,
    status         VARCHAR(50)  NOT NULL DEFAULT 'processing',
    error_message  TEXT,
    raw_event_type VARCHAR(100),
    CONSTRAINT valid_status CHECK (status IN ('processing', 'completed', 'failed'))
);

-- How many times this event was claimed. 1 = first try succeeded or is running.
ALTER TABLE __KITA_SCHEMA__.kita_webhook_claims
    ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1;

CREATE INDEX IF NOT EXISTS idx_webhook_claims_status
    ON __KITA_SCHEMA__.kita_webhook_claims (status);
CREATE INDEX IF NOT EXISTS idx_webhook_claims_claimed_at
    ON __KITA_SCHEMA__.kita_webhook_claims (claimed_at);

COMMENT ON TABLE __KITA_SCHEMA__.kita_webhook_claims IS
    'Claim-before-process ledger. completed = never process again; failed or stale processing = next delivery re-claims it.';

-- ============================================================================
-- kita_stripe_subscriptions: current state, one row per Stripe subscription
-- ============================================================================
CREATE TABLE IF NOT EXISTS __KITA_SCHEMA__.kita_stripe_subscriptions (
    subscription_id      VARCHAR(255) PRIMARY KEY,        -- sub_...
    customer_id          VARCHAR(255) NOT NULL,           -- cus_...

    -- Identity. client_reference_id is the product's own user key: pass it on
    -- the Payment Link URL (?client_reference_id=...) or on Checkout Session
    -- creation. Email is the fallback key for Payment Links without it.
    client_reference_id  VARCHAR(255),
    customer_email       VARCHAR(320),

    -- What they bought
    price_id             VARCHAR(255),
    product_id           VARCHAR(255),
    plan                 VARCHAR(100),                     -- KITA_STRIPE_PLANS[price_id] or price.lookup_key

    -- Stripe's own status, verbatim: active, trialing, past_due, unpaid,
    -- canceled, incomplete, incomplete_expired, paused
    status               VARCHAR(50)  NOT NULL,
    cancel_at_period_end BOOLEAN      NOT NULL DEFAULT false,
    current_period_end   TIMESTAMPTZ,
    canceled_at          TIMESTAMPTZ,
    ended_at             TIMESTAMPTZ,

    -- Money
    latest_invoice_id    VARCHAR(255),
    last_paid_at         TIMESTAMPTZ,
    last_amount_paid     BIGINT,                           -- minor units (cents)
    currency             VARCHAR(10),

    -- Out-of-order guard: Stripe does not guarantee delivery order. State
    -- columns change only when the incoming event is at least this new.
    last_event_created   BIGINT       NOT NULL DEFAULT 0,  -- event.created, unix seconds
    last_event_id        VARCHAR(255),

    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_kita_stripe_subs_client_ref
    ON __KITA_SCHEMA__.kita_stripe_subscriptions (client_reference_id);
CREATE INDEX IF NOT EXISTS idx_kita_stripe_subs_customer
    ON __KITA_SCHEMA__.kita_stripe_subscriptions (customer_id);
CREATE INDEX IF NOT EXISTS idx_kita_stripe_subs_email
    ON __KITA_SCHEMA__.kita_stripe_subscriptions (lower(customer_email));

COMMENT ON TABLE __KITA_SCHEMA__.kita_stripe_subscriptions IS
    'Written only by the kita-stripe webhook handler. Paying = status IN (active, trialing). See kita_stripe.state.is_paying().';

-- ============================================================================
-- kita_stripe_disputes: chargebacks; the product decides what to do
-- ============================================================================
CREATE TABLE IF NOT EXISTS __KITA_SCHEMA__.kita_stripe_disputes (
    dispute_id          VARCHAR(255) PRIMARY KEY,         -- dp_... / du_...
    charge_id           VARCHAR(255),
    payment_intent_id   VARCHAR(255),
    customer_id         VARCHAR(255),                     -- resolved from the charge
    amount              BIGINT,                           -- minor units
    currency            VARCHAR(10),
    reason              VARCHAR(100),                     -- fraudulent, product_not_received, ...
    status              VARCHAR(50)  NOT NULL,            -- needs_response, won, lost, ...
    evidence_due_by     TIMESTAMPTZ,
    opened_at           TIMESTAMPTZ,
    closed_at           TIMESTAMPTZ,
    last_event_created  BIGINT       NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_kita_stripe_disputes_customer
    ON __KITA_SCHEMA__.kita_stripe_disputes (customer_id);
