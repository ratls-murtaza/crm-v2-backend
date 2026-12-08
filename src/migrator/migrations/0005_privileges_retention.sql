-- 0005 Privileges and retention
-- app_runtime is not the owner of any table, so Row-Level Security always applies to it.

GRANT USAGE ON SCHEMA app, tenancy, billing, identity, config, leads, tasks, platform TO app_runtime;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA app TO app_runtime;
GRANT EXECUTE ON FUNCTION identity.resolve_access(uuid) TO app_runtime;

GRANT SELECT ON tenancy.tenants, tenancy.branches TO app_runtime;
GRANT SELECT ON billing.plans, billing.plan_features, billing.subscriptions TO app_runtime;

GRANT SELECT ON identity.actions TO app_runtime;
GRANT SELECT, INSERT, UPDATE ON identity.users TO app_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON
  identity.roles, identity.role_actions, identity.memberships, identity.grants, identity.teams
  TO app_runtime;
GRANT SELECT, INSERT ON identity.access_log TO app_runtime;
GRANT USAGE ON SEQUENCE identity.access_log_id_seq TO app_runtime;

GRANT SELECT ON config.compiled TO app_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON config.settings, config.lists TO app_runtime;

GRANT SELECT, INSERT, UPDATE ON
  leads.leads, leads.students, leads.journey_events, leads.documents, leads.token_sequences,
  tasks.tasks
  TO app_runtime;

GRANT SELECT, INSERT, UPDATE ON platform.outbox TO app_runtime;
GRANT SELECT, INSERT, UPDATE ON platform.webhook_events TO app_runtime;

-- config_deployer writes compiled config; config_admin edits layers (RATLS admin screen).
GRANT USAGE ON SCHEMA config, tenancy, app TO config_deployer, config_admin;
GRANT SELECT, INSERT ON config.compiled TO config_deployer;
GRANT SELECT, INSERT, UPDATE, DELETE ON config.layers, config.entries, config.changes TO config_admin;

-- Retention: access_log and webhook_events 90 days, sent outbox rows 7 days.
CREATE OR REPLACE FUNCTION platform.purge_old_rows() RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
  a bigint; w bigint; o bigint;
BEGIN
  DELETE FROM identity.access_log WHERE created_at < now() - interval '90 days';
  GET DIAGNOSTICS a = ROW_COUNT;
  DELETE FROM platform.webhook_events WHERE created_at < now() - interval '90 days';
  GET DIAGNOSTICS w = ROW_COUNT;
  DELETE FROM platform.outbox WHERE status = 'sent' AND sent_at < now() - interval '7 days';
  GET DIAGNOSTICS o = ROW_COUNT;
  RETURN jsonb_build_object('access_log', a, 'webhook_events', w, 'outbox', o);
END $$;
