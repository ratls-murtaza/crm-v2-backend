# RATLS CRM backend (crm-v2)

Milestone 1: **foundation, leads, tasks and the parent/student portal**, built to the design doc
*"RATLS CRM: Database Schema (Access, Configuration and Data)"*.

- Python 3.13 on AWS Lambda (arm64), API Gateway HTTP API, Firebase authentication
- Aurora PostgreSQL Serverless v2 through the **RDS Data API**: no VPC, no NAT gateway, no connection pool
- Row-Level Security on every client table; the app's database role can never see another client
- No third-party Python packages, so `sam build` works on Windows without Docker

## What's in it

| Area | What works |
|---|---|
| Access control | Deny by default, allows add up, deny always wins, checked at the record's branch, own/team/branch/all + portal `self`. `identity.resolve_access()` in SQL, cached by `permissions_version`. `log_only` / `enforce` per client. Last admin can't be removed. Every change logged. |
| Login | Firebase ID token verified (email/Google sign-ins need a verified email); user and client must be active; `X-Branch-Id` must be one of the user's branches; branch IP allow-lists. |
| Config | `config.layers / entries / changes / compiled / settings / lists`. Compiler for base → profile → group → tenant → env with merge/replace/append/remove/delete. Base and profile defaults ship with the code as a `release` change. |
| Leads | Create (with students), list with filters (stage, source, owner, tags, dates, not-contacted-for, search, `custom.<field>`), view, edit, stage changes, archive/restore, reassign, notes, journey, students. Phone/email masked unless the user holds `leads.view_phone` / `leads.view_email`. Client fields checked against the compiled `ui /fields`. |
| Tasks | Calls, follow-ups, appointments, virtual meetings: create, list, reschedule, complete with outcome, cancel, reassign. Keeps `next_task_at` / `last_contacted_at` on the lead. |
| Reminders | One-time EventBridge Scheduler entries per appointment (24 h and 1 h before by default, from `server /reminders`); switch off per client with `config.settings reminders`. Firing emits `task.reminder_due` (sending comes in milestone 2). |
| Portal | Parents/students see and edit only their linked enquiry (RLS on `app.lead_id`), view and book appointments. |
| Events | Transactional outbox → EventBridge bus `ratls-crm-<env>`, relayed within a second (and every minute as a backstop). |

## Layout

```
template.yaml               all AWS resources (SAM)
samconfig.toml              dev deploy settings (Mumbai, testv1)
src/shared/python/crm_shared/   shared layer: db, request pipeline, access rules, config compiler, Firebase
src/authorizer/             API Gateway Lambda authorizer
src/core/                   GET /v1/me, /v1/config/ui, /v1/config/lists/{key}
src/leads/  src/tasks/  src/portal/      APIs
src/workers/                outbox relay, reminder scheduler + firing
src/migrator/               migrations/*.sql, release defaults, create_tenant, daily maintenance
tests/                      58 tests against a real Postgres 16 (RLS included)
scripts/                    deploy.ps1 and Lambda payloads
```

## Deploy to the dev account (Windows)

You need the AWS CLI signed in to the **dev** account, the AWS SAM CLI, and Python 3.13 (it must match the Lambda runtime for `sam build`).
The account needs its **default VPC** in ap-south-1 (Aurora uses it; Lambdas don't).

```powershell
cd "C:\RATLS CRM\crm-v2"
.\scripts\deploy.ps1
```

This runs `sam validate`, `sam build`, `sam deploy` (you confirm the changeset), then the
migrator: it creates the `app_runtime` login, applies the SQL migrations, syncs the action
catalogue and releases the base config. The first deploy takes about 15 minutes (Aurora).
Later code-only deploys take 1-2 minutes.

**Create your first client.** In Firebase console → `testv1-a7084` → Authentication, copy your
user's UID into `scripts/payloads/create_tenant.json`, then:

```powershell
aws lambda invoke --function-name ratls-crm-dev-migrator --region ap-south-1 `
  --cli-binary-format raw-in-base64-out --payload fileb://scripts/payloads/create_tenant.json out.json
Get-Content out.json
```

> Email/password users must have a **verified email** (the design doc requires it). Users created
> by hand in the Firebase console aren't verified; sign in with Google, or verify the email first.

**Call the API.** The URL is the `ApiUrl` stack output. Get an ID token from your frontend
(`await auth.currentUser.getIdToken()`), then:

```powershell
$api = "https://xxxx.execute-api.ap-south-1.amazonaws.com"
$h = @{ Authorization = "Bearer $token" }
Invoke-RestMethod "$api/v1/me" -Headers $h
Invoke-RestMethod "$api/v1/leads" -Method Post -Headers $h -ContentType "application/json" `
  -Body '{"first_name":"Asha","phone":"9876543210","branch_id":"<branch id from /v1/me>","students":[{"full_name":"Kabir"}]}'
```

Staff requests send `X-Branch-Id` (the branch picked at login). Admins with access to all branches
can leave it out. Portal requests go to `/v1/portal/*` and may send `X-Lead-Id`.

**Add more users** to try roles: `scripts/payloads/add_counsellor.json` (any role key: `branch_head`,
`supervisor`, `counsellor`, `telecaller`, `parent` with `lead_id`, `student` with `lead_id`).

**Switch a client from test mode to enforcing** after 7 days without unexplained denials
(review them in `identity.access_log` where `kind = 'denial'`):
`UPDATE tenancy.tenants SET enforcement_mode = 'enforce' WHERE code = 'DEMO';` in the RDS Query Editor,
connected with the `OwnerDbSecretArn` output.

## Run the tests

Tests run the real handlers against a local PostgreSQL 16 through a stand-in for the Data API, as
the `app_runtime` role, so RLS is exercised for real.

```bash
# Postgres 16 listening on /tmp:5433 with trust auth for postgres and app_runtime
pip install pytest cryptography     # cryptography is only for signing test tokens
python -m pytest
```

## Choices worth knowing

- **Branch and IP checks run in the request pipeline, not the authorizer.** API Gateway caches the
  authorizer's answer per token, so it can't react to `X-Branch-Id`, and it can't return the doc's
  error codes. The checks and codes are the same as the doc's; they just run one step later.
- **In `log_only` mode** list endpoints aren't narrowed by scope (only by the branch picker), and
  single-record failures are logged and allowed. Masking is always enforced.
- **`resolve_access()` is cached per Lambda for up to 120 s** and dropped immediately when
  `permissions_version` changes (any role, grant, team, membership, plan or deactivation change).
- **Counsellors can create tasks** in their default role (needed to book appointments). Untick
  `tasks.create` in a client's role grid if they shouldn't.
- **Verified emails:** the design doc requires them for email/Google sign-ins. `RequireVerifiedEmail=false`
  in `samconfig.toml` turns this off for **dev only** (test accounts with dummy emails). Keep it `true`
  for uat and prod. Users are always matched by Firebase UID, never by email.
- **Migrations are append-only.** The migrator refuses to run if an applied file changed; add `0006_...sql`.

## Next milestones

1. Ingestion (`ingestion.sources/events`, website/Meta/Google webhooks, CSV import, re-enquiry),
   the `server /logic` rules engine (outcomes → next task, stage changes), WhatsApp + email sending.
2. Users/roles/grants/teams admin APIs (branch-head limits, seat limits), config admin screen API,
   `/register` with Razorpay.
3. Campaigns, reports and saved views, documents upload, calls.
