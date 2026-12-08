-- 0002 Identity and access control (design doc sections 1-5)
-- Rules: 1) nothing is allowed unless granted, 2) allows add up, widest scope wins,
-- 3) a deny always wins, even for admins, 4) checked at the record's branch,
-- 5) admins manage the whole client, branch heads their own branch; every change is
-- logged; the last admin can't be removed.

CREATE SCHEMA IF NOT EXISTS identity;

-- Staff scopes: own < team < branch < all. Parents and students have 'self'.
CREATE TYPE identity.access_scope AS ENUM ('self', 'own', 'team', 'branch', 'all');

CREATE TABLE identity.users (
  id           uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id    uuid NOT NULL REFERENCES tenancy.tenants(id),
  firebase_uid text UNIQUE,                     -- one person = one row = one Firebase account
  name         text NOT NULL,
  email        text,
  phone        text,                            -- E.164
  active       boolean NOT NULL DEFAULT true,
  deleted_at   timestamptz,                     -- deleted users keep their row for history
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  created_by   uuid
);
CREATE UNIQUE INDEX users_tenant_phone ON identity.users (tenant_id, phone) WHERE phone IS NOT NULL;
CREATE INDEX ON identity.users (tenant_id, active);
CREATE INDEX ON identity.users (tenant_id, lower(email));

-- Platform table: the action catalogue, synced from actions.py on every deploy.
CREATE TABLE identity.actions (
  key         text PRIMARY KEY,                 -- '<feature>.<verb>', e.g. 'leads.export'
  feature_key text NOT NULL,
  risky       boolean NOT NULL DEFAULT false,   -- UI asks for confirmation
  portal      boolean NOT NULL DEFAULT false,   -- portal.* actions for parents/students
  description text
);

CREATE TABLE identity.roles (
  id            uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id     uuid NOT NULL REFERENCES tenancy.tenants(id),
  key           text NOT NULL,                  -- 'admin', 'branch_head', 'counsellor', 'parent'
  label         text NOT NULL,
  is_admin      boolean NOT NULL DEFAULT false, -- every staff action, scope all (denies still win)
  is_portal     boolean NOT NULL DEFAULT false, -- parent / student roles
  from_template text,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  created_by    uuid,
  UNIQUE (tenant_id, key),
  CHECK (NOT (is_admin AND is_portal))
);

CREATE TABLE identity.role_actions (
  role_id    uuid NOT NULL REFERENCES identity.roles(id) ON DELETE CASCADE,
  tenant_id  uuid NOT NULL REFERENCES tenancy.tenants(id),
  action_key text NOT NULL REFERENCES identity.actions(key) ON DELETE CASCADE,
  scope      identity.access_scope NOT NULL,
  PRIMARY KEY (role_id, action_key)
);
CREATE INDEX ON identity.role_actions (tenant_id);

-- A user's role at a branch (staff; branch NULL = all branches) or on an enquiry (portal).
-- lead_id / student_id get their foreign keys in 0003, once the leads tables exist.
CREATE TABLE identity.memberships (
  id         uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id  uuid NOT NULL REFERENCES tenancy.tenants(id),
  user_id    uuid NOT NULL REFERENCES identity.users(id),
  role_id    uuid NOT NULL REFERENCES identity.roles(id),
  branch_id  uuid REFERENCES tenancy.branches(id),
  lead_id    uuid,
  student_id uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  created_by uuid,
  CHECK (lead_id IS NOT NULL OR student_id IS NULL)
);
CREATE UNIQUE INDEX memberships_staff_unique  ON identity.memberships (user_id, role_id, branch_id) NULLS NOT DISTINCT WHERE lead_id IS NULL;
CREATE UNIQUE INDEX memberships_portal_unique ON identity.memberships (user_id, role_id, lead_id) WHERE lead_id IS NOT NULL;
CREATE INDEX ON identity.memberships (tenant_id, branch_id);
CREATE INDEX ON identity.memberships (tenant_id, lead_id) WHERE lead_id IS NOT NULL;

CREATE TABLE identity.grants (                  -- one-off allow or deny
  id           uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id    uuid NOT NULL REFERENCES tenancy.tenants(id),
  subject_type text NOT NULL CHECK (subject_type IN ('user', 'role', 'branch')),
  subject_id   uuid NOT NULL,
  branch_id    uuid REFERENCES tenancy.branches(id),  -- NULL = every branch
  action_key   text NOT NULL REFERENCES identity.actions(key) ON DELETE CASCADE,
  effect       text NOT NULL CHECK (effect IN ('allow', 'deny')),
  scope        identity.access_scope,
  starts_at    timestamptz,
  expires_at   timestamptz,
  reason       text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  created_by   uuid,
  CHECK ((effect = 'allow' AND scope IS NOT NULL) OR (effect = 'deny' AND scope IS NULL)),
  CHECK (expires_at IS NULL OR starts_at IS NULL OR expires_at > starts_at)
);
CREATE INDEX ON identity.grants (tenant_id, subject_type, subject_id);

CREATE TABLE identity.teams (                   -- team and its members in one row
  id              uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id       uuid NOT NULL REFERENCES tenancy.tenants(id),
  branch_id       uuid NOT NULL REFERENCES tenancy.branches(id),
  name            text NOT NULL,
  lead_user_id    uuid REFERENCES identity.users(id),
  member_user_ids uuid[] NOT NULL DEFAULT '{}',
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  created_by      uuid
);
CREATE INDEX ON identity.teams (tenant_id, branch_id);
CREATE INDEX ON identity.teams USING gin (member_user_ids);

-- Permission changes and test-mode denials, kept 90 days.
CREATE TABLE identity.access_log (
  id            bigserial PRIMARY KEY,
  tenant_id     uuid NOT NULL,
  kind          text NOT NULL CHECK (kind IN ('change', 'denial')),
  actor_user_id uuid,
  action_key    text,
  table_name    text,
  op            text,
  old_row       jsonb,
  new_row       jsonb,
  data          jsonb,                          -- denials: {code, branch_id, record_id, enforced}
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON identity.access_log (tenant_id, kind, created_at DESC);

CREATE TRIGGER trg_touch BEFORE UPDATE ON identity.users FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON identity.roles FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON identity.teams FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

-- Portal role <=> lead_id set ------------------------------------------------------
CREATE OR REPLACE FUNCTION identity.check_membership() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  r identity.roles;
BEGIN
  SELECT * INTO r FROM identity.roles WHERE id = NEW.role_id;
  IF r.tenant_id <> NEW.tenant_id THEN
    RAISE EXCEPTION 'ROLE_OF_OTHER_CLIENT' USING ERRCODE = 'P0001';
  END IF;
  IF r.is_portal AND NEW.lead_id IS NULL THEN
    RAISE EXCEPTION 'PORTAL_ROLE_NEEDS_LEAD' USING ERRCODE = 'P0001';
  END IF;
  IF NOT r.is_portal AND NEW.lead_id IS NOT NULL THEN
    RAISE EXCEPTION 'STAFF_ROLE_CANNOT_HAVE_LEAD' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER trg_check BEFORE INSERT OR UPDATE ON identity.memberships
  FOR EACH ROW EXECUTE FUNCTION identity.check_membership();

-- Teams accept only active users of the same client --------------------------------
CREATE OR REPLACE FUNCTION identity.check_team() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  NEW.member_user_ids := ARRAY(SELECT DISTINCT unnest(NEW.member_user_ids));
  IF EXISTS (
    SELECT 1 FROM unnest(NEW.member_user_ids || COALESCE(ARRAY[NEW.lead_user_id], '{}')) AS m(uid)
     WHERE NOT EXISTS (SELECT 1 FROM identity.users u
                        WHERE u.id = m.uid AND u.tenant_id = NEW.tenant_id AND u.active)
  ) THEN
    RAISE EXCEPTION 'TEAM_MEMBER_INVALID' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER trg_check BEFORE INSERT OR UPDATE ON identity.teams
  FOR EACH ROW EXECUTE FUNCTION identity.check_team();

-- Change log + permissions_version bump --------------------------------------------
-- SECURITY DEFINER: the app role can't update tenants or write the log directly.
CREATE OR REPLACE FUNCTION identity.on_access_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
  t uuid := COALESCE(NEW.tenant_id, OLD.tenant_id);
BEGIN
  INSERT INTO identity.access_log (tenant_id, kind, actor_user_id, table_name, op, old_row, new_row)
  VALUES (t, 'change', app.user_id(), TG_TABLE_NAME, TG_OP,
          CASE WHEN TG_OP <> 'INSERT' THEN to_jsonb(OLD) END,
          CASE WHEN TG_OP <> 'DELETE' THEN to_jsonb(NEW) END);
  UPDATE tenancy.tenants SET permissions_version = permissions_version + 1 WHERE id = t;
  RETURN NULL;
END $$;

CREATE TRIGGER trg_log AFTER INSERT OR UPDATE OR DELETE ON identity.roles        FOR EACH ROW EXECUTE FUNCTION identity.on_access_change();
CREATE TRIGGER trg_log AFTER INSERT OR UPDATE OR DELETE ON identity.role_actions FOR EACH ROW EXECUTE FUNCTION identity.on_access_change();
CREATE TRIGGER trg_log AFTER INSERT OR UPDATE OR DELETE ON identity.memberships  FOR EACH ROW EXECUTE FUNCTION identity.on_access_change();
CREATE TRIGGER trg_log AFTER INSERT OR UPDATE OR DELETE ON identity.grants       FOR EACH ROW EXECUTE FUNCTION identity.on_access_change();
CREATE TRIGGER trg_log AFTER INSERT OR UPDATE OR DELETE ON identity.teams        FOR EACH ROW EXECUTE FUNCTION identity.on_access_change();

-- Deactivation: log it, bump the version, and take the user out of every team.
CREATE OR REPLACE FUNCTION identity.on_user_active_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
  IF NEW.active IS DISTINCT FROM OLD.active THEN
    INSERT INTO identity.access_log (tenant_id, kind, actor_user_id, table_name, op, old_row, new_row)
    VALUES (NEW.tenant_id, 'change', app.user_id(), 'users', 'UPDATE',
            jsonb_build_object('id', OLD.id, 'active', OLD.active),
            jsonb_build_object('id', NEW.id, 'active', NEW.active));
    UPDATE tenancy.tenants SET permissions_version = permissions_version + 1 WHERE id = NEW.tenant_id;
    IF NOT NEW.active THEN
      UPDATE identity.teams
         SET member_user_ids = array_remove(member_user_ids, NEW.id),
             lead_user_id = NULLIF(lead_user_id, NEW.id)
       WHERE tenant_id = NEW.tenant_id
         AND (NEW.id = ANY (member_user_ids) OR lead_user_id = NEW.id);
    END IF;
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER trg_user_active AFTER UPDATE OF active ON identity.users
  FOR EACH ROW EXECUTE FUNCTION identity.on_user_active_change();

-- A plan change alters features, so it invalidates permission caches too.
CREATE OR REPLACE FUNCTION identity.on_subscription_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
  UPDATE tenancy.tenants SET permissions_version = permissions_version + 1
   WHERE id = COALESCE(NEW.tenant_id, OLD.tenant_id);
  RETURN NULL;
END $$;
CREATE TRIGGER trg_bump AFTER INSERT OR UPDATE OR DELETE ON billing.subscriptions
  FOR EACH ROW EXECUTE FUNCTION identity.on_subscription_change();

-- Rule 5: the last admin can't be removed -------------------------------------------
-- An admin = active user with a tenant-wide membership in an is_admin role and no
-- active deny on permissions.manage. Checked at commit (deferred).
CREATE OR REPLACE FUNCTION identity.ensure_admin_exists() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
  t uuid := COALESCE(NEW.tenant_id, OLD.tenant_id);
BEGIN
  IF NOT EXISTS (SELECT 1 FROM tenancy.tenants WHERE id = t) THEN
    RETURN NULL;
  END IF;
  IF NOT EXISTS (
    SELECT 1
      FROM identity.memberships m
      JOIN identity.roles r ON r.id = m.role_id AND r.is_admin
      JOIN identity.users u ON u.id = m.user_id AND u.active AND u.deleted_at IS NULL
     WHERE m.tenant_id = t AND m.branch_id IS NULL AND m.lead_id IS NULL
       AND NOT EXISTS (
         SELECT 1 FROM identity.grants g
          WHERE g.tenant_id = t AND g.subject_type = 'user' AND g.subject_id = u.id
            AND g.action_key = 'permissions.manage' AND g.effect = 'deny'
            AND (g.starts_at IS NULL OR g.starts_at <= now())
            AND (g.expires_at IS NULL OR g.expires_at > now()))
  ) THEN
    RAISE EXCEPTION 'NO_ADMIN_LEFT' USING ERRCODE = 'P0001';
  END IF;
  RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER trg_no_admin_left AFTER UPDATE OR DELETE ON identity.memberships
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION identity.ensure_admin_exists();
CREATE CONSTRAINT TRIGGER trg_no_admin_left AFTER INSERT OR UPDATE ON identity.grants
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION identity.ensure_admin_exists();
CREATE CONSTRAINT TRIGGER trg_no_admin_left AFTER UPDATE OF active, deleted_at ON identity.users
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION identity.ensure_admin_exists();
CREATE CONSTRAINT TRIGGER trg_no_admin_left AFTER UPDATE OF is_admin ON identity.roles
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION identity.ensure_admin_exists();

-- resolve_access(user_id): one function computes a user's permissions --------------
-- Runs as the caller, so RLS keeps it inside the current client. The API caches the
-- result 60-300 s, keyed by permissions_version.
--
-- Result:
-- { "user_id", "tenant_id", "version", "enforcement_mode", "admin": bool,
--   "features": ["leads","tasks"],
--   "branches": ["<branch uuid>" | "*"],                 -- where the user has staff roles
--   "allow": { "leads.edit": { "<branch>|*": "own" } },  -- widest scope per branch
--   "deny":  { "leads.export": ["*"] },
--   "teams": { "<branch>": ["<user uuid>", ...] },
--   "portal": [ { "lead_id", "student_id", "role", "actions": [...] } ],
--   "sources": { "leads.edit@<branch>": ["role:counsellor"] },
--   "valid_until": timestamptz | null }                  -- earliest grant start/expiry
CREATE OR REPLACE FUNCTION identity.resolve_access(p_user_id uuid) RETURNS jsonb
LANGUAGE sql STABLE AS $$
WITH u AS (
  SELECT id, tenant_id FROM identity.users
   WHERE id = p_user_id AND active AND deleted_at IS NULL
),
t AS (
  SELECT t.id, t.permissions_version, t.enforcement_mode
    FROM tenancy.tenants t JOIN u ON u.tenant_id = t.id
),
staff_m AS (
  SELECT m.role_id, m.branch_id, r.key AS role_key, r.is_admin
    FROM identity.memberships m
    JOIN identity.roles r ON r.id = m.role_id
   WHERE m.user_id = p_user_id AND m.lead_id IS NULL AND NOT r.is_portal
),
all_g AS (
  SELECT g.* FROM identity.grants g JOIN u ON g.tenant_id = u.tenant_id
),
active_g AS (
  SELECT * FROM all_g
   WHERE (starts_at IS NULL OR starts_at <= now())
     AND (expires_at IS NULL OR expires_at > now())
),
rules AS (
  -- role actions, at the branch of the membership
  SELECT ra.action_key AS action, COALESCE(m.branch_id::text, '*') AS branch,
         'allow' AS effect, ra.scope, 'role:' || m.role_key AS source
    FROM staff_m m JOIN identity.role_actions ra ON ra.role_id = m.role_id
  UNION ALL
  -- admin roles: every staff action, scope all
  SELECT a.key, COALESCE(m.branch_id::text, '*'), 'allow', 'all'::identity.access_scope, 'role:' || m.role_key
    FROM staff_m m JOIN identity.actions a ON NOT a.portal
   WHERE m.is_admin
  UNION ALL
  -- grants to a role apply where the user holds that role
  SELECT g.action_key,
         CASE WHEN g.branch_id IS NULL THEN COALESCE(m.branch_id::text, '*')
              WHEN m.branch_id IS NULL OR m.branch_id = g.branch_id THEN g.branch_id::text
         END,
         g.effect, g.scope, 'grant:' || g.id
    FROM active_g g JOIN staff_m m ON g.subject_type = 'role' AND g.subject_id = m.role_id
  UNION ALL
  -- grants to the user
  SELECT g.action_key, COALESCE(g.branch_id::text, '*'), g.effect, g.scope, 'grant:' || g.id
    FROM active_g g
   WHERE g.subject_type = 'user' AND g.subject_id = p_user_id
  UNION ALL
  -- grants to a branch apply to staff working there
  SELECT g.action_key, g.subject_id::text, g.effect, g.scope, 'grant:' || g.id
    FROM active_g g
   WHERE g.subject_type = 'branch'
     AND EXISTS (SELECT 1 FROM staff_m m WHERE m.branch_id IS NULL OR m.branch_id = g.subject_id)
),
allow_b AS (
  SELECT action, branch, max(scope) AS scope
    FROM rules WHERE effect = 'allow' AND branch IS NOT NULL
   GROUP BY action, branch
),
allow_j AS (
  SELECT COALESCE(jsonb_object_agg(action, by_branch), '{}'::jsonb) AS j FROM (
    SELECT action, jsonb_object_agg(branch, scope) AS by_branch FROM allow_b GROUP BY action
  ) x
),
deny_j AS (
  SELECT COALESCE(jsonb_object_agg(action, branches), '{}'::jsonb) AS j FROM (
    SELECT action, jsonb_agg(DISTINCT branch) AS branches
      FROM rules WHERE effect = 'deny' AND branch IS NOT NULL GROUP BY action
  ) x
),
sources_j AS (
  SELECT COALESCE(jsonb_object_agg(k, s), '{}'::jsonb) AS j FROM (
    SELECT action || '@' || branch AS k, jsonb_agg(DISTINCT source) AS s
      FROM rules WHERE branch IS NOT NULL GROUP BY action, branch
  ) x
),
features_j AS (
  SELECT COALESCE(jsonb_agg(DISTINCT pf.feature_key), '[]'::jsonb) AS j
    FROM billing.subscriptions s
    JOIN u ON u.tenant_id = s.tenant_id
    JOIN billing.plan_features pf ON pf.plan_id = s.plan_id
   WHERE s.status IN ('trialing', 'active', 'past_due')
),
branches_j AS (
  SELECT COALESCE(jsonb_agg(DISTINCT COALESCE(branch_id::text, '*')), '[]'::jsonb) AS j FROM staff_m
),
teams_j AS (
  SELECT COALESCE(jsonb_object_agg(branch_id, members), '{}'::jsonb) AS j FROM (
    SELECT tm.branch_id::text AS branch_id, jsonb_agg(DISTINCT mem) AS members
      FROM identity.teams tm
      CROSS JOIN LATERAL unnest(tm.member_user_ids || COALESCE(ARRAY[tm.lead_user_id], '{}')) AS mem
     WHERE p_user_id = ANY (tm.member_user_ids) OR tm.lead_user_id = p_user_id
     GROUP BY tm.branch_id
  ) x
),
portal_j AS (
  SELECT COALESCE(jsonb_agg(jsonb_build_object(
           'lead_id', m.lead_id, 'student_id', m.student_id, 'role', r.key,
           'actions', COALESCE((SELECT jsonb_agg(ra.action_key ORDER BY ra.action_key)
                                  FROM identity.role_actions ra WHERE ra.role_id = r.id), '[]'::jsonb))
         ), '[]'::jsonb) AS j
    FROM identity.memberships m
    JOIN identity.roles r ON r.id = m.role_id AND r.is_portal
   WHERE m.user_id = p_user_id AND m.lead_id IS NOT NULL
),
valid_j AS (
  SELECT min(x) AS v FROM (
    SELECT expires_at AS x FROM all_g WHERE expires_at > now()
    UNION ALL
    SELECT starts_at FROM all_g WHERE starts_at > now()
  ) y
)
SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM u) THEN NULL ELSE
  jsonb_build_object(
    'user_id', p_user_id,
    'tenant_id', (SELECT tenant_id FROM u),
    'version', (SELECT permissions_version FROM t),
    'enforcement_mode', (SELECT enforcement_mode FROM t),
    'admin', EXISTS (SELECT 1 FROM staff_m WHERE is_admin AND branch_id IS NULL),
    'features', (SELECT j FROM features_j),
    'branches', (SELECT j FROM branches_j),
    'allow', (SELECT j FROM allow_j),
    'deny', (SELECT j FROM deny_j),
    'teams', (SELECT j FROM teams_j),
    'portal', (SELECT j FROM portal_j),
    'sources', (SELECT j FROM sources_j),
    'valid_until', (SELECT v FROM valid_j)
  ) END
$$;

-- RLS ------------------------------------------------------------------------------
ALTER TABLE identity.users        ENABLE ROW LEVEL SECURITY;
ALTER TABLE identity.roles        ENABLE ROW LEVEL SECURITY;
ALTER TABLE identity.role_actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE identity.memberships  ENABLE ROW LEVEL SECURITY;
ALTER TABLE identity.grants       ENABLE ROW LEVEL SECURITY;
ALTER TABLE identity.teams        ENABLE ROW LEVEL SECURITY;
ALTER TABLE identity.access_log   ENABLE ROW LEVEL SECURITY;

-- The authorizer finds the user by Firebase UID before it knows the client.
CREATE POLICY tenant_isolation ON identity.users
  USING (tenant_id = app.tenant_id()
         OR firebase_uid = NULLIF(current_setting('app.firebase_uid', true), ''))
  WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON identity.roles        USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON identity.role_actions USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON identity.memberships  USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON identity.grants       USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON identity.teams        USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON identity.access_log   USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
