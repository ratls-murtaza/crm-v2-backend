"""Migrator Lambda: runs as the database owner ('migrator' master user) through the Data API.

Invoke with one of:
  {"action": "migrate"}             create/refresh app_runtime, apply new migrations,
                                    release plans + actions + base config, recompile clients
  {"action": "create_tenant", ...}  new client (see provision.create_tenant)
  {"action": "add_user", ...}       dev helper: add a staff or portal user with a role
  {"action": "compile", "tenant_code": "KWC"}   recompile one client (or all if omitted)
  {"action": "maintenance"}         daily: monthly partitions + retention (scheduled)
"""

import hashlib
import json
import os

from crm_shared import provision
from crm_shared.db import Db
from crm_shared.log import log

import release_data
from sqlsplit import split_sql

HERE = os.path.dirname(os.path.abspath(__file__))
MIGRATIONS_DIR = os.path.join(HERE, "migrations")
ENV = os.environ.get("ENV_NAME", "dev")


def owner_db():
    return Db(secret_arn=os.environ.get("DB_OWNER_SECRET_ARN"))


def _app_password():
    import boto3
    secret = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["APP_DB_SECRET_ARN"])
    return json.loads(secret["SecretString"])["password"]


def ensure_app_role(db, password):
    if "'" in password:
        raise ValueError("app password must not contain quotes")
    with db.transaction() as tx:
        exists = tx.one("SELECT 1 AS x FROM pg_roles WHERE rolname = 'app_runtime'")
        verb = "ALTER" if exists else "CREATE"
        tx.execute(f"{verb} ROLE app_runtime LOGIN PASSWORD '{password}'")


def apply_migrations(db, directory=MIGRATIONS_DIR):
    with db.transaction() as tx:
        tx.execute("CREATE TABLE IF NOT EXISTS public.schema_migrations ("
                   " version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {r["version"]: r["checksum"] for r in tx.query("SELECT version, checksum FROM public.schema_migrations")}
    applied = []
    for name in sorted(f for f in os.listdir(directory) if f.endswith(".sql")):
        text = open(os.path.join(directory, name), encoding="utf-8").read()
        checksum = hashlib.sha256(text.encode()).hexdigest()
        if name in done:
            if done[name] != checksum:
                raise RuntimeError(f"{name} changed after it was applied; add a new migration instead")
            continue
        with db.transaction() as tx:  # one file = one transaction: all or nothing
            for stmt in split_sql(text):
                tx.execute(stmt)
            tx.execute("INSERT INTO public.schema_migrations (version, checksum) VALUES (:v, :c)",
                       v=name, c=checksum)
        log("migration_applied", file=name)
        applied.append(name)
    return applied


def release(db):
    with db.transaction() as tx:
        for p in release_data.PLANS:
            plan_id = tx.one(
                "INSERT INTO billing.plans (key, name, price_paise, interval, limits) VALUES (:k, :n, :p, :i, :l::jsonb)"
                " ON CONFLICT (key) DO UPDATE SET name = EXCLUDED.name, limits = EXCLUDED.limits RETURNING id",
                k=p["key"], n=p["name"], p=p["price_paise"], i=p["interval"], l=p["limits"])["id"]
            for f in p["features"]:
                tx.execute("INSERT INTO billing.plan_features (plan_id, feature_key) VALUES (:p::uuid, :f)"
                           " ON CONFLICT DO NOTHING", p=plan_id, f=f)
        actions = provision.sync_actions(tx)
        change = provision.release_layer_entries(tx, "base", "base", release_data.BASE, "Release: base defaults")
        for profile, entries in release_data.PROFILES.items():
            provision.release_layer_entries(tx, "profile", profile, entries, f"Release: {profile} profile")
        provision.ensure_layer(tx, "env", ENV)
        compiled = provision.compile_all(tx, ENV, change)
        tx.query("SELECT platform.ensure_month_partitions('leads.journey_events', 3)")
    return {"actions": actions, "compiled": compiled}


def handler(event, context=None):
    event = event or {}
    action = event.get("action", "migrate")
    db = owner_db()
    if action == "migrate":
        ensure_app_role(db, _app_password())
        applied = apply_migrations(db)
        result = release(db)
        return {"applied": applied, **result}
    if action == "create_tenant":
        with db.transaction() as tx:
            out = provision.create_tenant(
                tx, code=event["code"], name=event["name"], institution_type=event["institution_type"],
                plan_key=event.get("plan_key", "growth"), branches=event["branches"], admin=event["admin"],
                env=ENV, groups=event.get("groups", []), subdomain=event.get("subdomain"),
                enforcement_mode=event.get("enforcement_mode", "log_only"))
        return json.loads(json.dumps(out, default=str))
    if action == "add_user":
        with db.transaction() as tx:
            t = tx.one("SELECT id FROM tenancy.tenants WHERE code = :c", c=event["tenant_code"])
            tx.query("SELECT set_config('app.tenant_id', :t, true)", t=str(t["id"]))
            role = tx.one("SELECT id FROM identity.roles WHERE tenant_id = :t::uuid AND key = :k",
                          t=t["id"], k=event["role"])
            branch = None
            if event.get("branch_code"):
                branch = tx.one("SELECT id FROM tenancy.branches WHERE tenant_id = :t::uuid AND code = :c",
                                t=t["id"], c=event["branch_code"])["id"]
            user = tx.one("SELECT id FROM identity.users WHERE firebase_uid = :f", f=event["firebase_uid"]) \
                or tx.one("INSERT INTO identity.users (tenant_id, firebase_uid, name, email, phone)"
                          " VALUES (:t::uuid, :f, :n, :e, :p) RETURNING id",
                          t=t["id"], f=event["firebase_uid"], n=event["name"], e=event.get("email"),
                          p=event.get("phone"))
            tx.execute("INSERT INTO identity.memberships (tenant_id, user_id, role_id, branch_id, lead_id)"
                       " VALUES (:t::uuid, :u::uuid, :r::uuid, :b::uuid, :l::uuid)",
                       t=t["id"], u=user["id"], r=role["id"], b=branch, l=event.get("lead_id"))
        return {"user_id": str(user["id"])}
    if action == "compile":
        with db.transaction() as tx:
            if event.get("tenant_code"):
                t = tx.one("SELECT id FROM tenancy.tenants WHERE code = :c", c=event["tenant_code"])
                return {"compiled": provision.compile_tenant(tx, t["id"], ENV)}
            return {"compiled": provision.compile_all(tx, ENV)}
    if action == "maintenance":
        with db.transaction() as tx:
            parts = tx.value("SELECT platform.ensure_month_partitions('leads.journey_events', 3)")
            purged = tx.value("SELECT platform.purge_old_rows() AS purged")
        log("maintenance", partitions=parts, purged=purged)
        return {"partitions": parts, "purged": purged}
    raise ValueError(f"unknown action {action}")
