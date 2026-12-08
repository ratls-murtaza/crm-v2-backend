"""Fixtures for building a client with users, roles and leads."""

import itertools
import json

from crm_shared import provision
from crm_shared.db import Db
from fake_rds import FakeRdsData

import release_data
from migrator import release

_n = itertools.count(1)


def owner_db():
    return Db(client=FakeRdsData(user="postgres"), cluster_arn="arn:test", secret_arn="arn:test", database="crm")


_released = False


def ensure_release():
    global _released
    if not _released:
        release(owner_db())
        _released = True


def make_tenant(enforcement_mode="enforce", plan_key="growth", branches=("AND", "THN"), institution_type="school"):
    ensure_release()
    i = next(_n)
    code = f"T{i}"
    with owner_db().transaction() as tx:
        out = provision.create_tenant(
            tx, code=code, name=f"Client {i}", institution_type=institution_type, plan_key=plan_key,
            branches=[{"code": b, "name": b.title()} for b in branches],
            admin={"name": "Admin", "email": f"admin{i}@example.com", "firebase_uid": f"uid-admin-{i}"},
            env="dev", enforcement_mode=enforcement_mode)
        tx.execute("INSERT INTO config.lists (tenant_id, list_key, value, label) VALUES"
                   " (:t::uuid, 'grade', 'Grade 1', 'Grade 1'), (:t::uuid, 'grade', 'Grade 2', 'Grade 2')",
                   t=out["tenant_id"])
    out["code"] = code
    out["tenant_id"] = str(out["tenant_id"])
    out["admin_user_id"] = str(out["admin_user_id"])
    out["branches"] = {k: str(v) for k, v in out["branches"].items()}
    out["roles"] = {k: str(v) for k, v in out["roles"].items()}
    return out


def add_user(t, role, branch=None, name=None, lead_id=None):
    i = next(_n)
    with owner_db().transaction(tenant_id=t["tenant_id"]) as tx:
        uid = tx.one("INSERT INTO identity.users (tenant_id, firebase_uid, name) VALUES (:t::uuid, :f, :n) RETURNING id",
                     t=t["tenant_id"], f=f"uid-{i}", n=name or f"{role} {i}")["id"]
        tx.execute("INSERT INTO identity.memberships (tenant_id, user_id, role_id, branch_id, lead_id)"
                   " VALUES (:t::uuid, :u::uuid, :r::uuid, :b::uuid, :l::uuid)",
                   t=t["tenant_id"], u=uid, r=t["roles"][role],
                   b=t["branches"][branch] if branch else None, l=lead_id)
    return str(uid)


def owner_exec(tenant, sql, **params):
    with owner_db().transaction(tenant_id=tenant["tenant_id"]) as tx:
        return tx.query(sql, **params)


def event(route_key, user_id, tenant_id, path=None, body=None, query=None, headers=None, ip="10.0.0.1",
          raw_path=None):
    method, template = route_key.split(" ", 1)
    raw = raw_path or template
    for k, v in (path or {}).items():
        raw = raw.replace("{" + k + "}", v)
    return {
        "routeKey": route_key,
        "rawPath": raw,
        "pathParameters": path or {},
        "queryStringParameters": query or {},
        "headers": headers or {},
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"requestId": "test", "http": {"method": method, "sourceIp": ip},
                           "authorizer": {"lambda": {"user_id": user_id, "tenant_id": tenant_id}}},
    }


def call(handler, route_key, t, user_id, **kw):
    res = handler(event(route_key, user_id, t["tenant_id"], **kw))
    body = json.loads(res["body"]) if res.get("body") else None
    return res["statusCode"], body
