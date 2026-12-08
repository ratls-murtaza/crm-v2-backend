import datetime as dt
import json

import outbox_relay
import reminders
import tasks_api
from crm_shared.db import Db
from fake_rds import FakeRdsData
from helpers import add_user, call, make_tenant, owner_exec


def app_db():
    return Db(client=FakeRdsData(), cluster_arn="a", secret_arn="s", database="crm")


class FakeEvents:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def put_events(self, Entries):
        if self.fail:
            return {"Entries": [{"ErrorCode": "X", "ErrorMessage": "nope"} for _ in Entries]}
        self.sent.extend(Entries)
        return {"Entries": [{"EventId": str(i)} for i, _ in enumerate(Entries)]}


class FakeScheduler:
    class exceptions:
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self):
        self.schedules = {}

    def create_schedule(self, Name, **kw):
        self.schedules[Name] = kw

    def delete_schedule(self, Name, GroupName):
        if Name not in self.schedules:
            raise self.exceptions.ResourceNotFoundException()
        del self.schedules[Name]


def _appointment(t, user, hours=48):
    due = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)).isoformat()
    status, task = call(tasks_api.handler, "POST /v1/tasks", t, user, headers={"x-branch-id": t["branches"]["AND"]},
                        body={"type": "appointment", "due_at": due})
    assert status == 201
    return task


def test_outbox_relay_sends_and_retries():
    t = make_tenant()
    c = add_user(t, "counsellor", "AND")
    _appointment(t, c)
    failing = FakeEvents(fail=True)
    out = outbox_relay.handler(db=app_db(), events_client=failing)
    assert out["sent"] == 0 and out["failed"] >= 1
    owner_exec(t, "UPDATE platform.outbox SET available_at = now() WHERE status = 'pending'")
    ok = FakeEvents()
    out = outbox_relay.handler(db=app_db(), events_client=ok)
    assert out["sent"] >= 1
    details = [json.loads(e["Detail"]) for e in ok.sent if e["DetailType"] == "task.created"]
    mine = [d for d in details if d["tenant_id"] == t["tenant_id"]]
    assert len(mine) == 1 and mine[0]["event_id"] and mine[0]["type"] == "appointment"
    assert outbox_relay.handler(db=app_db(), events_client=ok)["sent"] == 0   # nothing sent twice


def test_reminders_schedule_reschedule_cancel_and_fire():
    t = make_tenant()
    c = add_user(t, "counsellor", "AND")
    task = _appointment(t, c, hours=48)
    sched = FakeScheduler()
    ev = {"detail": {"task_id": task["id"], "tenant_id": t["tenant_id"]}}
    assert reminders.scheduler_handler(ev, db=app_db(), client=sched)["created"] == 2     # 24 h and 1 h before
    assert set(sched.schedules) == {f"r-{task['id']}-1440", f"r-{task['id']}-60"}

    # Firing: marks the task and emits task.reminder_due once.
    payload = json.loads(sched.schedules[f"r-{task['id']}-60"]["Target"]["Input"])
    assert reminders.fire_handler(payload, db=app_db()) == {"reminded": True}
    assert reminders.fire_handler(payload, db=app_db()) == {"duplicate": True}

    # Rescheduled to 30 minutes from now: only the reminders still in the future remain.
    new_due = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=90)).isoformat()
    call(tasks_api.handler, "PATCH /v1/tasks/{id}", t, c, path={"id": task["id"]},
         headers={"x-branch-id": t["branches"]["AND"]}, body={"due_at": new_due})
    reminders.scheduler_handler(ev, db=app_db(), client=sched)
    assert set(sched.schedules) == {f"r-{task['id']}-60"}
    # The old schedule's payload is now stale.
    assert reminders.fire_handler({**payload, "minutes": 1440}, db=app_db()) == {"stale": True}

    call(tasks_api.handler, "POST /v1/tasks/{id}/cancel", t, c, path={"id": task["id"]},
         headers={"x-branch-id": t["branches"]["AND"]})
    reminders.scheduler_handler(ev, db=app_db(), client=sched)
    assert sched.schedules == {}


def test_reminders_can_be_switched_off():
    t = make_tenant()
    c = add_user(t, "counsellor", "AND")
    task = _appointment(t, c)
    owner_exec(t, "INSERT INTO config.settings (tenant_id, key, value) VALUES (:t::uuid, 'reminders', '{\"appointment\": false}')",
               t=t["tenant_id"])
    sched = FakeScheduler()
    out = reminders.scheduler_handler({"detail": {"task_id": task["id"], "tenant_id": t["tenant_id"]}},
                                      db=app_db(), client=sched)
    assert out["created"] == 0
