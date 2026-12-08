"""End-to-end through the real Lambda handlers, the Data API layer and Postgres RLS."""

import datetime as dt

import pytest

import core_api
import leads_api
import portal_api
import tasks_api
from helpers import add_user, call, make_tenant, owner_exec

L, T, C, P = leads_api.handler, tasks_api.handler, core_api.handler, portal_api.handler


def future(hours=48):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)).isoformat()


@pytest.fixture(scope="module")
def world(database):
    t = make_tenant(enforcement_mode="enforce")
    and_, thn = t["branches"]["AND"], t["branches"]["THN"]
    w = {
        "t": t, "AND": and_, "THN": thn, "admin": t["admin_user_id"],
        "c1": add_user(t, "counsellor", "AND"), "c2": add_user(t, "counsellor", "AND"),
        "tele": add_user(t, "telecaller", "AND"), "head_thn": add_user(t, "branch_head", "THN"),
        "sup": add_user(t, "supervisor", "AND"),
    }
    owner_exec(t, "INSERT INTO identity.teams (tenant_id, branch_id, name, lead_user_id, member_user_ids)"
                  " VALUES (:t::uuid, :b::uuid, 'Team A', :s::uuid, ARRAY[:c1::uuid])",
               t=t["tenant_id"], b=and_, s=w["sup"], c1=w["c1"])
    return w


def H(w, branch="AND"):
    return {"x-branch-id": w[branch]}


def create(w, user, phone, branch="AND", **extra):
    body = {"first_name": "Asha", "last_name": "Rao", "phone": phone, "email": "asha@example.com",
            "custom": {"relation": "Mother"}, "students": [{"full_name": "Kabir", "grade": "Grade 1"}], **extra}
    return call(L, "POST /v1/leads", w["t"], w[user], headers=H(w, branch), body=body)


def test_me(world):
    status, body = call(C, "GET /v1/me", world["t"], world["c1"], headers=H(world))
    assert status == 200 and body["mode"] == "staff"
    assert [b["code"] for b in body["branches"]] == ["AND"]
    assert body["ui_config"]["version"] >= 1


def test_wrong_branch_header_is_no_access_for_mode(world):
    status, body = call(C, "GET /v1/me", world["t"], world["c1"], headers=H(world, "THN"))
    assert status == 403 and body["error"]["code"] == "NO_ACCESS_FOR_MODE"


def test_create_and_mask(world):
    status, lead = create(world, "c1", "98765 43210")
    assert status == 201, lead
    assert lead["phone"] == "+91******3210" and lead["phone_masked"]       # counsellor: masked
    assert lead["students"][0]["grade"] == "Grade 1"
    status, full = call(L, "GET /v1/leads/{id}", world["t"], world["tele"], path={"id": lead["id"]}, headers=H(world))
    assert status == 404  # telecaller: own scope, not their lead
    status, full = call(L, "GET /v1/leads/{id}", world["t"], world["admin"], path={"id": lead["id"]})
    assert full["phone"] == "+919876543210"                                 # admin sees full phone


def test_validation(world):
    status, body = create(world, "c1", "9000000001", custom={"relation": "Uncle"})
    assert status == 422 and "relation" in body["error"]["details"]
    status, body = create(world, "c1", "9000000002", custom={"nope": 1})
    assert status == 422
    status, body = create(world, "c1", "12345")
    assert status == 422 and body["error"]["code"] == "INVALID_PHONE"
    status, body = create(world, "c1", "9000000003", stage=99)
    assert status == 422 and body["error"]["code"] == "INVALID_STAGE"


def test_duplicate_phone(world):
    assert create(world, "c1", "9111111111")[0] == 201
    status, body = create(world, "c2", "+91 91111 11111")
    assert status == 409 and body["error"]["code"] == "DUPLICATE_PHONE"
    assert "lead_id" not in body["error"]["details"]   # c2 can't see c1's lead, so no id leaked


def test_own_scope_lists_and_edits(world):
    _, mine = create(world, "c2", "9222222222")
    _, items = call(L, "GET /v1/leads", world["t"], world["c2"], headers=H(world))
    ids = {i["id"] for i in items["items"]}
    assert mine["id"] in ids and all(i["owner_user_id"] == world["c2"] for i in items["items"])
    status, _ = call(L, "PATCH /v1/leads/{id}", world["t"], world["c1"], path={"id": mine["id"]},
                     headers=H(world), body={"stage": 1})
    assert status == 404                                          # someone else's lead
    status, upd = call(L, "PATCH /v1/leads/{id}", world["t"], world["c2"], path={"id": mine["id"]},
                       headers=H(world), body={"stage": 1, "custom": {"occupation": "Doctor", "relation": None}})
    assert status == 200 and upd["stage"] == 1 and upd["custom"] == {"occupation": "Doctor"}
    _, j = call(L, "GET /v1/leads/{id}/journey", world["t"], world["c2"], path={"id": mine["id"]}, headers=H(world))
    assert [e["event_key"] for e in j["items"]][:3] == ["UPDATED", "STAGE_CHANGED", "CREATED"]


def test_team_scope_supervisor(world):
    _, c1_lead = create(world, "c1", "9333333333")
    _, c2_lead = create(world, "c2", "9444444444")
    _, items = call(L, "GET /v1/leads", world["t"], world["sup"], headers=H(world))
    ids = {i["id"] for i in items["items"]}
    assert c1_lead["id"] in ids and c2_lead["id"] not in ids      # c1 is on the supervisor's team


def test_branch_head_only_own_branch(world):
    _, lead = create(world, "c1", "9555555555")
    status, _ = call(L, "GET /v1/leads/{id}", world["t"], world["head_thn"], path={"id": lead["id"]}, headers=H(world, "THN"))
    assert status == 403                                          # AND lead, THN head: denied at record's branch
    status, created = create(world, "head_thn", "9555555556", branch="THN")
    assert status == 201 and created["phone"] == "+919555555556"  # branch heads see full phones


def test_filters(world):
    create(world, "c1", "9666666666", source="facebook", tags=["vip"])
    _, items = call(L, "GET /v1/leads", world["t"], world["admin"],
                    query={"source": "facebook", "tag": "vip", "custom.relation": "Mother", "count": "true"})
    assert items["total"] == 1 and items["items"][0]["source"] == "facebook"
    _, items = call(L, "GET /v1/leads", world["t"], world["admin"], query={"q": "6666"})
    assert len(items["items"]) == 1
    status, _ = call(L, "GET /v1/leads", world["t"], world["admin"], query={"sort": "phone; drop table"})
    assert status == 400


def test_reassign(world):
    _, lead = create(world, "c1", "9777777777")
    status, body = call(L, "POST /v1/leads/{id}/reassign", world["t"], world["c1"], path={"id": lead["id"]},
                        headers=H(world), body={"owner_user_id": world["c2"]})
    assert status == 403 and body["error"]["code"] == "PERMISSION_DENIED"  # counsellors can't reassign
    status, body = call(L, "POST /v1/leads/{id}/reassign", world["t"], world["sup"], path={"id": lead["id"]},
                        headers=H(world), body={"owner_user_id": world["c2"]})
    assert status == 200 and body["owner_user_id"] == world["c2"]
    status, body = call(L, "POST /v1/leads/{id}/reassign", world["t"], world["admin"], path={"id": lead["id"]},
                        body={"owner_user_id": world["head_thn"]})
    assert status == 422 and body["error"]["code"] == "OWNER_NOT_AT_BRANCH"


def test_tasks_flow(world):
    _, lead = create(world, "c1", "9888888888")
    status, task = call(T, "POST /v1/tasks", world["t"], world["c1"], headers=H(world),
                        body={"lead_id": lead["id"], "type": "appointment", "due_at": future(), "duration_min": 30})
    assert status == 201, task
    _, got = call(L, "GET /v1/leads/{id}", world["t"], world["c1"], path={"id": lead["id"]}, headers=H(world))
    assert got["next_task_at"] is not None
    status, body = call(T, "POST /v1/tasks", world["t"], world["c1"], headers=H(world),
                        body={"lead_id": lead["id"], "type": "appointment"})
    assert status == 422                                          # appointments need a time
    _, mine = call(T, "GET /v1/tasks", world["t"], world["c1"], headers=H(world), query={"owner_user_id": "me"})
    assert task["id"] in {x["id"] for x in mine["items"]}
    _, theirs = call(T, "GET /v1/tasks", world["t"], world["c2"], headers=H(world))
    assert task["id"] not in {x["id"] for x in theirs["items"]}
    status, done = call(T, "POST /v1/tasks/{id}/complete", world["t"], world["c1"], path={"id": task["id"]},
                        headers=H(world), body={"outcome_key": "visited", "outcome_note": "Liked the campus"})
    assert status == 200 and done["status"] == "done"
    status, body = call(T, "POST /v1/tasks/{id}/cancel", world["t"], world["c1"], path={"id": task["id"]}, headers=H(world))
    assert status == 409 and body["error"]["code"] == "TASK_NOT_OPEN"
    _, got = call(L, "GET /v1/leads/{id}", world["t"], world["c1"], path={"id": lead["id"]}, headers=H(world))
    assert got["last_contacted_at"] is not None and got["next_task_at"] is None
    topics = [r["topic"] for r in owner_exec(world["t"], "SELECT topic FROM platform.outbox WHERE payload->>'task_id' = :id",
                                             id=task["id"])]
    assert topics == ["task.created", "task.completed"]


def test_task_for_someone_else_needs_distribute(world):
    status, body = call(T, "POST /v1/tasks", world["t"], world["c1"], headers=H(world),
                        body={"type": "call", "owner_user_id": world["c2"], "due_at": future()})
    assert status == 403
    status, body = call(T, "POST /v1/tasks", world["t"], world["admin"],
                        body={"type": "call", "owner_user_id": world["c2"], "branch_id": world["AND"], "due_at": future()})
    assert status == 201


def test_portal(world):
    t = world["t"]
    _, lead = create(world, "c1", "9999999999")
    _, other = create(world, "c1", "9999999998")
    parent = add_user(t, "parent", lead_id=lead["id"])
    status, prof = call(P, "GET /v1/portal/profile", t, parent, raw_path="/v1/portal/profile")
    assert status == 200 and prof["lead_id"] == lead["id"] and prof["students"][0]["full_name"] == "Kabir"
    status, _ = call(P, "PATCH /v1/portal/profile", t, parent, raw_path="/v1/portal/profile", body={"stage": 5})
    assert status == 422                                          # parents can't move stages
    status, _ = call(P, "PATCH /v1/portal/profile", t, parent, raw_path="/v1/portal/profile", body={"pincode": "400069"})
    assert status == 200
    status, appt = call(P, "POST /v1/portal/appointments", t, parent, raw_path="/v1/portal/appointments",
                        body={"due_at": future(72)})
    assert status == 201
    status, body = call(P, "GET /v1/portal/profile", t, parent, raw_path="/v1/portal/profile",
                        headers={"x-lead-id": other["id"]})
    assert status == 403 and body["error"]["code"] == "NO_ACCESS_FOR_MODE"
    # Portal users can't call staff endpoints, and staff can't use the portal.
    status, body = call(L, "GET /v1/leads", t, parent)
    assert status == 403 and body["error"]["code"] == "NO_ACCESS_FOR_MODE"
    status, body = call(P, "GET /v1/portal/profile", t, world["c1"], raw_path="/v1/portal/profile")
    assert status == 403
    # The counsellor sees the booking on their task list (they own the lead).
    _, mine = call(T, "GET /v1/tasks", world["t"], world["c1"], headers=H(world), query={"lead_id": lead["id"]})
    assert appt["id"] in {x["id"] for x in mine["items"]}


def test_ui_config_etag(world):
    status, body = call(C, "GET /v1/config/ui", world["t"], world["c1"], headers=H(world))
    assert status == 200 and body["config"]["stages"][0]["name"] == "Enquiry"   # school profile
    import json
    res = C(__import__("helpers").event("GET /v1/config/ui", world["c1"], world["t"]["tenant_id"],
                                         headers={**H(world), "if-none-match": f'"{body["hash"]}"'}))
    assert res["statusCode"] == 304
    _, lists = call(C, "GET /v1/config/lists/{list_key}", world["t"], world["c1"], headers=H(world),
                    path={"list_key": "grade"})
    assert [i["value"] for i in lists["items"]] == ["Grade 1", "Grade 2"]
