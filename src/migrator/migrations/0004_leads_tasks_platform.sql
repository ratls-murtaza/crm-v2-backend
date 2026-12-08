-- 0004 Leads (enquiries), tasks and platform plumbing (design doc section 8)
-- Portal requests set app.lead_id; then RLS returns only that enquiry's rows.

CREATE SCHEMA IF NOT EXISTS leads;
CREATE SCHEMA IF NOT EXISTS tasks;
CREATE SCHEMA IF NOT EXISTS platform;

-- Leads ---------------------------------------------------------------------------
CREATE TABLE leads.leads (
  id                    uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id             uuid NOT NULL REFERENCES tenancy.tenants(id),
  branch_id             uuid NOT NULL REFERENCES tenancy.branches(id),
  owner_user_id         uuid REFERENCES identity.users(id),
  first_name            text NOT NULL,
  last_name             text,
  phone                 text,                       -- E.164
  alt_phone             text,
  email                 text,
  source                text NOT NULL DEFAULT 'manual',
  source_date           timestamptz NOT NULL DEFAULT now(),
  stage                 smallint NOT NULL DEFAULT 0, -- names and colours come from config /stages
  tags                  text[] NOT NULL DEFAULT '{}',
  pincode               text,
  custom                jsonb NOT NULL DEFAULT '{}',
  last_contacted_at     timestamptz,
  next_task_at          timestamptz,
  busy_count            int NOT NULL DEFAULT 0,
  no_interest_count     int NOT NULL DEFAULT 0,
  reenquiry_count       int NOT NULL DEFAULT 0,
  whatsapp_window_until timestamptz,
  whatsapp_opt_out_at   timestamptz,
  email_opt_out_at      timestamptz,
  archived_at           timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  created_by            uuid
);
CREATE UNIQUE INDEX leads_tenant_phone ON leads.leads (tenant_id, phone) WHERE phone IS NOT NULL;
CREATE INDEX ON leads.leads (tenant_id, branch_id, owner_user_id);
CREATE INDEX ON leads.leads (tenant_id, stage);
CREATE INDEX ON leads.leads (tenant_id, last_contacted_at);
CREATE INDEX ON leads.leads (tenant_id, created_at DESC);
CREATE INDEX ON leads.leads USING gin (custom);
CREATE INDEX ON leads.leads USING gin (tags);
CREATE INDEX leads_name_trgm ON leads.leads
  USING gin ((first_name || ' ' || COALESCE(last_name, '')) gin_trgm_ops);

CREATE TABLE leads.students (
  id             uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id      uuid NOT NULL REFERENCES tenancy.tenants(id),
  lead_id        uuid NOT NULL REFERENCES leads.leads(id),
  position       smallint NOT NULL DEFAULT 1,
  full_name      text NOT NULL,
  grade          text,
  board          text,
  date_of_birth  date,
  current_school text,
  token_no       text,
  custom         jsonb NOT NULL DEFAULT '{}',
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  created_by     uuid
);
CREATE UNIQUE INDEX students_token ON leads.students (tenant_id, token_no) WHERE token_no IS NOT NULL;
CREATE INDEX ON leads.students (tenant_id, lead_id);

-- Journey: partitioned by month on created_at
CREATE TABLE leads.journey_events (
  id            uuid NOT NULL DEFAULT app.uuid_v7(),
  tenant_id     uuid NOT NULL,
  lead_id       uuid NOT NULL,
  branch_id     uuid,
  event_key     text NOT NULL,          -- 'CREATED', 'STAGE_CHANGED', 'NOTE', 'TASK_DONE', 'REASSIGNED'
  title         text NOT NULL,
  description   text,
  stage_before  smallint,
  stage_after   smallint,
  actor_user_id uuid,
  task_id       uuid,
  data          jsonb NOT NULL DEFAULT '{}',
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  created_by    uuid,
  PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);
CREATE INDEX ON leads.journey_events (tenant_id, lead_id, created_at DESC);
CREATE TABLE leads.journey_events_default PARTITION OF leads.journey_events DEFAULT;

CREATE TABLE leads.documents (
  id           uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id    uuid NOT NULL REFERENCES tenancy.tenants(id),
  lead_id      uuid NOT NULL REFERENCES leads.leads(id),
  student_id   uuid REFERENCES leads.students(id),
  doc_type     text NOT NULL,
  file_key     text NOT NULL,          -- S3 key under <tenant>/...
  file_name    text NOT NULL,
  size_bytes   bigint,
  uploaded_via text NOT NULL DEFAULT 'staff' CHECK (uploaded_via IN ('staff', 'parent')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  created_by   uuid
);
CREATE INDEX ON leads.documents (tenant_id, lead_id);

CREATE TABLE leads.token_sequences (
  tenant_id     uuid NOT NULL REFERENCES tenancy.tenants(id),
  prefix        text NOT NULL,
  academic_year text NOT NULL,
  next_value    bigint NOT NULL DEFAULT 1,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  created_by    uuid,
  PRIMARY KEY (tenant_id, prefix, academic_year)
);

ALTER TABLE identity.memberships
  ADD CONSTRAINT memberships_lead_fk    FOREIGN KEY (lead_id)    REFERENCES leads.leads(id),
  ADD CONSTRAINT memberships_student_fk FOREIGN KEY (student_id) REFERENCES leads.students(id);

-- Tasks (appointments and virtual meetings are tasks with that type) -------------
CREATE TABLE tasks.tasks (
  id                uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id         uuid NOT NULL REFERENCES tenancy.tenants(id),
  branch_id         uuid NOT NULL REFERENCES tenancy.branches(id),
  owner_user_id     uuid REFERENCES identity.users(id),
  lead_id           uuid REFERENCES leads.leads(id),
  student_id        uuid REFERENCES leads.students(id),
  type              text NOT NULL CHECK (type IN ('call', 'appointment', 'virtual_meeting', 'follow_up')),
  status            text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'cancelled', 'missed')),
  title             text,
  due_at            timestamptz,
  duration_min      int CHECK (duration_min IS NULL OR duration_min > 0),
  meet_link         text,
  calendar_event_id text,
  auto_created      boolean NOT NULL DEFAULT false,
  created_by_event  text,                -- the server /logic event that created it
  outcome_key       text,
  outcome_note      text,
  completed_at      timestamptz,
  completed_by      uuid,
  reminder_sent_at  timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  created_by        uuid
);
CREATE INDEX ON tasks.tasks (tenant_id, owner_user_id, due_at) WHERE status = 'open';
CREATE INDEX ON tasks.tasks (tenant_id, lead_id);
CREATE INDEX ON tasks.tasks (tenant_id, branch_id, status, due_at);

CREATE TRIGGER trg_touch BEFORE UPDATE ON leads.leads           FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON leads.students        FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON leads.documents       FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON leads.token_sequences FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();
CREATE TRIGGER trg_touch BEFORE UPDATE ON tasks.tasks           FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

-- Platform plumbing ---------------------------------------------------------------
-- Outbox: written in the same transaction as the change, relayed to EventBridge.
CREATE TABLE platform.outbox (
  id           uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  tenant_id    uuid,
  topic        text NOT NULL,          -- 'lead.created', 'task.created', 'task.reminder_due'
  payload      jsonb NOT NULL,
  status       text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
  attempts     int NOT NULL DEFAULT 0,
  available_at timestamptz NOT NULL DEFAULT now(),
  last_error   text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  sent_at      timestamptz
);
CREATE INDEX ON platform.outbox (status, available_at);

CREATE TABLE platform.webhook_events (  -- platform table; also drops repeated requests
  id           uuid PRIMARY KEY DEFAULT app.uuid_v7(),
  provider     text NOT NULL,          -- 'meta', 'razorpay', 'ses', 'google', 'scheduler'
  event_id     text NOT NULL,
  payload      jsonb,
  processed_at timestamptz,
  error        text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (provider, event_id)
);

-- Monthly partitions for partitioned tables; the maintenance Lambda calls this daily.
CREATE OR REPLACE FUNCTION platform.ensure_month_partitions(p_table regclass, p_months_ahead int DEFAULT 3)
RETURNS int LANGUAGE plpgsql AS $$
DECLARE
  m date := date_trunc('month', now())::date;
  last_m date := (date_trunc('month', now()) + make_interval(months => p_months_ahead))::date;
  part text;
  made int := 0;
BEGIN
  WHILE m <= last_m LOOP
    part := p_table::text || '_' || to_char(m, 'YYYYMM');
    IF to_regclass(part) IS NULL THEN
      EXECUTE format('CREATE TABLE %s PARTITION OF %s FOR VALUES FROM (%L) TO (%L)',
                     part, p_table, m, (m + interval '1 month')::date);
      made := made + 1;
    END IF;
    m := (m + interval '1 month')::date;
  END LOOP;
  RETURN made;
END $$;

SELECT platform.ensure_month_partitions('leads.journey_events', 3);

-- RLS --------------------------------------------------------------------------------
ALTER TABLE leads.leads           ENABLE ROW LEVEL SECURITY;
ALTER TABLE leads.students        ENABLE ROW LEVEL SECURITY;
ALTER TABLE leads.journey_events  ENABLE ROW LEVEL SECURITY;
ALTER TABLE leads.documents       ENABLE ROW LEVEL SECURITY;
ALTER TABLE leads.token_sequences ENABLE ROW LEVEL SECURITY;
ALTER TABLE tasks.tasks           ENABLE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON leads.leads
  USING (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR id = app.lead_id()))
  WITH CHECK (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR id = app.lead_id()));
CREATE POLICY tenant_isolation ON leads.students
  USING (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR lead_id = app.lead_id()))
  WITH CHECK (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR lead_id = app.lead_id()));
CREATE POLICY tenant_isolation ON leads.journey_events
  USING (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR lead_id = app.lead_id()))
  WITH CHECK (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR lead_id = app.lead_id()));
CREATE POLICY tenant_isolation ON leads.documents
  USING (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR lead_id = app.lead_id()))
  WITH CHECK (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR lead_id = app.lead_id()));
CREATE POLICY tenant_isolation ON leads.token_sequences
  USING (tenant_id = app.tenant_id()) WITH CHECK (tenant_id = app.tenant_id());
CREATE POLICY tenant_isolation ON tasks.tasks
  USING (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR lead_id = app.lead_id()))
  WITH CHECK (tenant_id = app.tenant_id() AND (app.lead_id() IS NULL OR lead_id = app.lead_id()));
