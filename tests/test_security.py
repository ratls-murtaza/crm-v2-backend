"""Isolation between clients, test mode, last admin, teams, IP allow-lists, authorizer."""

import pytest

import authorizer
import leads_api
from crm_shared.db import Db
from crm_shared.errors import Conflict
from crm_shared.firebase import InvalidToken
from fake_rds import FakeRdsData
from helpers import add_user, call, make_tenant, owner_db, owner_exec

L = leads_api.handler


def app_db():
    return Db(client=FakeRdsData(), cluster_arn="a", secret_arn="s", database="crm")


def test_rls_blocks_other_clients_even_with_their_ids():
    a, b = make_tenant(), make_tenant()
    status, lead = call(L, "POST /v1/leads", a, a["admin_user_id"], body={
        "first_name": "X", "phone": "9123456780", "branch_id": a["branches"]["AND"]})
    assert status == 201
    status, _ = call(L, "GET /v1/leads/{id}", b, b["admin_user_id"], path={"id": lead["id"]})
    assert status == 404
    with app_db().transaction(tenant_id=b["tenant_id"]) as tx:
        assert tx.query("SELECT id FROM leads.leads") == []
        assert tx.query("SELECT id FROM identity.users WHERE tenant_id = :t::uuid", t=a["tenant_id"]) == []
    with app_db().transaction() as tx:           # no tenant set at all: nothing
        assert tx.query("SELECT id FROM leads.leads") == []
    # Writing into another client is refused by WITH CHECK.
    status, body = call(L, "POST /v1/leads", b, b["admin_user_id"], body={
        "first_name": "X", "phone": "9123456781", "branch_id": a["branches"]["AND"]})
    assert status == 422  # branch not found within b


def test_log_only_logs_and_allows():
    t = make_tenant(enforcement_mode="log_only")
    tele = add_user(t, "telecaller", "AND")
    _, lead = call(L, "POST /v1/leads", t, t["admin_user_id"], body={
        "first_name": "Y", "phone": "9123456782", "branch_id": t["branches"]["AND"]})
    status, _ = call(L, "POST /v1/leads/{id}/archive", t, tele, path={"id": lead["id"]},
                     headers={"x-branch-id": t["branches"]["AND"]})
    assert status == 200                                   # test mode: allowed...
    rows = owner_exec(t, "SELECT action_key, data FROM identity.access_log WHERE kind = 'denial' AND actor_user_id = :u::uuid",
                      u=tele)
    assert rows and rows[0]["action_key"] == "leads.delete"
    assert rows[0]["data"]["enforced"] is False             # ...and logged


def test_last_admin_cannot_be_removed():
    t = make_tenant()
    with pytest.raises(Conflict) as e:
        with app_db().transaction(tenant_id=t["tenant_id"], user_id=t["admin_user_id"]) as tx:
            tx.execute("UPDATE identity.users SET active = false WHERE id = :u::uuid", u=t["admin_user_id"])
    assert e.value.code == "NO_ADMIN_LEFT"
    second = add_user(t, "admin")
    with app_db().transaction(tenant_id=t["tenant_id"], user_id=second) as tx:
        tx.execute("UPDATE identity.users SET active = false WHERE id = :u::uuid", u=t["admin_user_id"])
    # deny on permissions.manage for the remaining admin is also blocked
    with pytest.raises(Conflict):
        with app_db().transaction(tenant_id=t["tenant_id"], user_id=second) as tx:
            tx.execute("INSERT INTO identity.grants (tenant_id, subject_type, subject_id, action_key, effect)"
                       " VALUES (:t::uuid, 'user', :u::uuid, 'permissions.manage', 'deny')", t=t["tenant_id"], u=second)


def test_permission_change_is_logged_and_bumps_version():
    t = make_tenant()
    before = owner_exec(t, "SELECT permissions_version AS v FROM tenancy.tenants WHERE id = :t::uuid", t=t["tenant_id"])[0]["v"]
    c = add_user(t, "counsellor", "AND")
    after = owner_exec(t, "SELECT permissions_version AS v FROM tenancy.tenants WHERE id = :t::uuid", t=t["tenant_id"])[0]["v"]
    assert after > before
    logs = owner_exec(t, "SELECT table_name, op FROM identity.access_log WHERE kind = 'change' AND tenant_id = :t::uuid"
                         " AND new_row->>'user_id' = :u", t=t["tenant_id"], u=c)
    assert ("memberships", "INSERT") in {(r["table_name"], r["op"]) for r in logs}


def test_deny_grant_takes_effect_immediately():
    t = make_tenant()
    c = add_user(t, "counsellor", "AND")
    hdr = {"x-branch-id": t["branches"]["AND"]}
    assert call(L, "GET /v1/leads", t, c, headers=hdr)[0] == 200
    owner_exec(t, "INSERT INTO identity.grants (tenant_id, subject_type, subject_id, action_key, effect)"
                  " VALUES (:t::uuid, 'user', :u::uuid, 'leads.view', 'deny')", t=t["tenant_id"], u=c)
    status, body = call(L, "GET /v1/leads", t, c, headers=hdr)
    assert status == 403 and body["error"]["code"] == "PERMISSION_DENIED"


def test_deactivated_user_leaves_teams():
    t = make_tenant()
    s, c = add_user(t, "supervisor", "AND"), add_user(t, "counsellor", "AND")
    owner_exec(t, "INSERT INTO identity.teams (tenant_id, branch_id, name, lead_user_id, member_user_ids)"
                  " VALUES (:t::uuid, :b::uuid, 'T', :s::uuid, ARRAY[:c::uuid])", t=t["tenant_id"], b=t["branches"]["AND"], s=s, c=c)
    owner_exec(t, "UPDATE identity.users SET active = false WHERE id = :c::uuid", c=c)
    team = owner_exec(t, "SELECT member_user_ids FROM identity.teams WHERE tenant_id = :t::uuid", t=t["tenant_id"])[0]
    assert team["member_user_ids"] == []


def test_ip_allow_list():
    t = make_tenant()
    c = add_user(t, "counsellor", "AND")
    owner_exec(t, "UPDATE tenancy.branches SET allowed_ips = ARRAY['203.0.113.0/24'] WHERE id = :b::uuid",
               b=t["branches"]["AND"])
    hdr = {"x-branch-id": t["branches"]["AND"]}
    status, body = call(L, "GET /v1/leads", t, c, headers=hdr, ip="198.51.100.7")
    assert status == 403 and body["error"]["code"] == "IP_NOT_ALLOWED"
    assert call(L, "GET /v1/leads", t, c, headers=hdr, ip="203.0.113.9")[0] == 200


def test_feature_not_in_plan():
    t = make_tenant(plan_key="starter")      # starter: leads + tasks, no portal
    lead_status, lead = call(L, "POST /v1/leads", t, t["admin_user_id"], body={
        "first_name": "Z", "phone": "9123456783", "branch_id": t["branches"]["AND"]})
    parent = add_user(t, "parent", lead_id=lead["id"])
    import portal_api
    status, body = call(portal_api.handler, "GET /v1/portal/profile", t, parent, raw_path="/v1/portal/profile")
    assert status == 403 and body["error"]["code"] == "FEATURE_NOT_IN_PLAN"


def test_authorizer():
    t = make_tenant()

    def verify(token, project, require_verified_email=True):
        if token != "good":
            raise InvalidToken("bad")
        return {"sub": f"uid-admin-{t['code'][1:]}"}

    ev = {"headers": {"Authorization": "Bearer good"}}
    res = authorizer.handler(ev, db=app_db(), verify=verify)
    assert res["isAuthorized"] and res["context"]["user_id"] == t["admin_user_id"]
    assert not authorizer.handler({"headers": {"Authorization": "Bearer bad"}}, db=app_db(), verify=verify)["isAuthorized"]
    assert not authorizer.handler({"headers": {}}, db=app_db(), verify=verify)["isAuthorized"]
    owner_exec(t, "UPDATE tenancy.tenants SET status = 'suspended' WHERE id = :t::uuid", t=t["tenant_id"])
    assert not authorizer.handler(ev, db=app_db(), verify=verify)["isAuthorized"]


def test_unknown_firebase_user_gets_nothing():
    res = authorizer.handler({"headers": {"authorization": "Bearer x"}}, db=app_db(),
                             verify=lambda tok, p, **kw: {"sub": "stranger"})
    assert res == {"isAuthorized": False}
