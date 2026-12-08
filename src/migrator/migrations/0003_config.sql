-- 0003 Tenant configuration (design doc sections 6, 7 and 9)
-- layers + entries hold the settings, changes records every edit, compiled holds the
-- finished result, settings + lists hold what staff edit in the app's Settings.
-- layers, entries and changes are platform tables only RATLS staff edit.

CREATE SCHEMA IF NOT EXISTS config;

CREATE TABLE config.layers (
  id         uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  kind       text NOT NULL CHECK (kind IN ('base', 'profile', 'group', 'tenant', 'env')),
  key        text NOT NULL,                       -- 'base', 'coaching', 'bcg', 'KWC', 'prod'
  tenant_id  uuid REFERENCES tenancy.tenants(id), -- tenant layers only
  extends    text[] NOT NULL DEFAULT '{}',        -- tenant layers: merge order, e.g. {profile:coaching,group:bcg}
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, key),
  CHECK ((kind = 'tenant') = (tenant_id IS NOT NULL))
);

CREATE TABLE config.entries (
  id         uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  layer_id   uuid NOT NULL REFERENCES config.layers(id) ON DELETE CASCADE,
  doc        text NOT NULL CHECK (doc IN ('ui', 'server')),
  path       text NOT NULL CHECK (path LIKE '/%'),   -- '/fields/grade', '/logic/CALL SUCCESSFUL'
  op         text NOT NULL DEFAULT 'merge'
             CHECK (op IN ('merge', 'replace', 'append', 'remove', 'delete')),
  value      jsonb,
  version    int NOT NULL DEFAULT 1,
  updated_by uuid,
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (layer_id, doc, path)
);

CREATE TABLE config.changes (
  id          uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  kind        text NOT NULL CHECK (kind IN ('edit', 'release', 'migration')),
  title       text NOT NULL,
  status      text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'applied', 'reverted')),
  items       jsonb NOT NULL DEFAULT '[]',          -- [{layer, doc, path, op, value, old_value}]
  author      uuid,
  approved_by uuid,
  applied_at  timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now(),
  CHECK (approved_by IS NULL OR approved_by <> author)
);

CREATE TABLE config.compiled (
  tenant_id   uuid NOT NULL REFERENCES tenancy.tenants(id),
  doc         text NOT NULL CHECK (doc IN ('ui', 'server')),
  version     int NOT NULL,
  config      jsonb NOT NULL,
  config_hash text NOT NULL,
  change_id   uuid REFERENCES config.changes(id),
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, doc, version)               -- highest version is live; last 50 kept
);

CREATE TABLE config.settings (                        -- one value per key
  tenant_id  uuid NOT NULL REFERENCES tenancy.tenants(id),
  branch_id  uuid REFERENCES tenancy.branches(id),    -- NULL = all branches
  key        text NOT NULL,                           -- 'academic_year', 'office_hours', 'reminders'
  value      jsonb NOT NULL,
  updated_by uuid,
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX settings_pk ON config.settings (tenant_id, branch_id, key) NULLS NOT DISTINCT;

CREATE TABLE config.lists (                           -- many rows per key
  id         uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id  uuid NOT NULL REFERENCES tenancy.tenants(id),
  branch_id  uuid REFERENCES tenancy.branches(id),    -- NULL = all branches
  list_key   text NOT NULL,                           -- 'grade', 'course', 'tag', 'holiday'
  value      text NOT NULL,
  label      text,
  data       jsonb,
  sort       int NOT NULL DEFAULT 0,
  active     boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  created_by uuid
);
CREATE UNIQUE INDEX lists_unique ON config.lists (tenant_id, branch_id, list_key, value) NULLS NOT DISTINCT;
CREATE INDEX ON config.lists (tenant_id, list_key);

CREATE TRIGGER trg_touch BEFORE UPDATE ON config.lists FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

-- Keep only the last 50 compiled versions per client and doc.
CREATE OR REPLACE FUNCTION config.prune_compiled() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  DELETE FROM config.compiled
   WHERE tenant_id = NEW.tenant_id AND doc = NEW.doc AND version <= NEW.version - 50;
  RETURN NULL;
END $$;
CREATE TRIGGER trg_prune AFTER INSERT ON config.compiled
  FOR EACH ROW EXECUTE FUNCTION config.prune_compiled();

ALTER TABLE config.compiled ENABLE ROW LEVEL SECURITY;
ALTER TABLE config.settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE config.lists    ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON config.compiled USING (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON config.settings USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON config.lists    USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
