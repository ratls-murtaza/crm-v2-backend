-- 0001 Foundation: helpers, database roles, tenancy and billing
-- Design doc: "RATLS CRM: Database Schema (Access, Configuration and Data)", sections 4 and 8.
-- Conventions: PK id uuid (UUIDv7); client tables carry tenant_id, created_at, updated_at,
-- created_by, have RLS on and an index starting with tenant_id. Phones are E.164 text.

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE SCHEMA IF NOT EXISTS app;        -- helper functions only
CREATE SCHEMA IF NOT EXISTS tenancy;
CREATE SCHEMA IF NOT EXISTS billing;

-- Database roles (section 4). app_runtime (LOGIN) is created by the migrator before this
-- file runs, with its password from Secrets Manager. The others are group roles that
-- RATLS staff are granted when needed.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_admin')  THEN CREATE ROLE platform_admin  NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'config_admin')    THEN CREATE ROLE config_admin    NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'config_deployer') THEN CREATE ROLE config_deployer NOLOGIN; END IF;
END $$;

-- UUIDv7: time-ordered ids, so new rows append to the end of indexes.
CREATE OR REPLACE FUNCTION app.uuid_v7() RETURNS uuid
LANGUAGE sql VOLATILE AS $$
  SELECT encode(
    set_bit(set_bit(
      overlay(uuid_send(gen_random_uuid())
              PLACING substring(int8send(floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint) FROM 3)
              FROM 1 FOR 6),
      52, 1), 53, 1),
    'hex')::uuid
$$;

-- Per-transaction session values, set by the API with set_config(..., true).
-- Unset values are NULL, so a forgotten tenant matches no rows.
CREATE OR REPLACE FUNCTION app.tenant_id() RETURNS uuid LANGUAGE sql STABLE AS
$$ SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid $$;

CREATE OR REPLACE FUNCTION app.user_id() RETURNS uuid LANGUAGE sql STABLE AS
$$ SELECT NULLIF(current_setting('app.user_id', true), '')::uuid $$;

-- Portal requests: set to the parent's/student's enquiry; NULL for staff.
CREATE OR REPLACE FUNCTION app.lead_id() RETURNS uuid LANGUAGE sql STABLE AS
$$ SELECT NULLIF(current_setting('app.lead_id', true), '')::uuid $$;

CREATE OR REPLACE FUNCTION app.touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END $$;

-- Tenancy ---------------------------------------------------------------------
CREATE TABLE tenancy.tenants (
  id                  uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  code                text NOT NULL UNIQUE,                    -- 'BCGAE', 'KWC', 'ORA'
  name                text NOT NULL,
  subdomain           text UNIQUE,
  institution_type    text NOT NULL,                           -- 'school' | 'coaching' | 'preschool' | 'university'
  timezone            text NOT NULL DEFAULT 'Asia/Kolkata',
  support_email       text,
  status              text NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active', 'suspended', 'cancelled')),
  enforcement_mode    text NOT NULL DEFAULT 'log_only'         -- every client starts in test mode
                      CHECK (enforcement_mode IN ('log_only', 'enforce')),
  permissions_version bigint NOT NULL DEFAULT 1,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  created_by          uuid
);

CREATE TABLE tenancy.branches (
  id          uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id   uuid NOT NULL REFERENCES tenancy.tenants(id),
  code        text NOT NULL,
  name        text NOT NULL,
  allowed_ips text[] NOT NULL DEFAULT '{}',                   -- empty = any IP
  active      boolean NOT NULL DEFAULT true,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  created_by  uuid,
  UNIQUE (tenant_id, code)
);

-- Platform table (no tenant yet): self-serve /register
CREATE TABLE tenancy.signups (
  id                       uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  email                    text NOT NULL,
  phone                    text,
  institution_type         text NOT NULL,
  plan_key                 text NOT NULL,
  status                   text NOT NULL DEFAULT 'started'
                           CHECK (status IN ('started', 'paid', 'provisioned', 'failed')),
  razorpay_subscription_id text,
  tenant_id                uuid REFERENCES tenancy.tenants(id),
  created_at               timestamptz NOT NULL DEFAULT now(),
  updated_at               timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON tenancy.signups (status);

-- Billing (platform tables except subscriptions) ---------------------------------
CREATE TABLE billing.plans (
  id          uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  key         text NOT NULL UNIQUE,                            -- 'starter', 'growth', 'pro'
  name        text NOT NULL,
  price_paise bigint NOT NULL DEFAULT 0,
  interval    text NOT NULL DEFAULT 'month' CHECK (interval IN ('month', 'year')),
  limits      jsonb NOT NULL DEFAULT '{}',                     -- {"users":25,"branches":2,"whatsapp":...,"ai":...}
  status      text NOT NULL DEFAULT 'active',
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE billing.plan_features (
  plan_id     uuid NOT NULL REFERENCES billing.plans(id) ON DELETE CASCADE,
  feature_key text NOT NULL,                                   -- 'leads', 'tasks', 'campaigns', 'portal'
  PRIMARY KEY (plan_id, feature_key)
);

CREATE TABLE billing.subscriptions (
  id                       uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id                uuid NOT NULL REFERENCES tenancy.tenants(id),
  plan_id                  uuid NOT NULL REFERENCES billing.plans(id),
  status                   text NOT NULL DEFAULT 'active'
                           CHECK (status IN ('trialing', 'active', 'past_due', 'cancelled')),
  razorpay_subscription_id text UNIQUE,
  extra_seats              int NOT NULL DEFAULT 0 CHECK (extra_seats >= 0),
  extra_branches           int NOT NULL DEFAULT 0 CHECK (extra_branches >= 0),
  current_period_end       timestamptz,
  created_at               timestamptz NOT NULL DEFAULT now(),
  updated_at               timestamptz NOT NULL DEFAULT now(),
  created_by               uuid
);
CREATE INDEX ON billing.subscriptions (tenant_id, status);

CREATE TRIGGER trg_touch BEFORE UPDATE ON tenancy.tenants        FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON tenancy.branches       FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON tenancy.signups        FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON billing.subscriptions  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

ALTER TABLE tenancy.tenants       ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenancy.branches      ENABLE ROW LEVEL SECURITY;
ALTER TABLE billing.subscriptions ENABLE ROW LEVEL SECURITY;

CREATE POLICY tenant_self      ON tenancy.tenants       USING (id = app.tenant_id());
CREATE POLICY tenant_isolation ON tenancy.branches      USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON billing.subscriptions USING (tenant_id = app.tenant_id());
