"""Appointment reminders with EventBridge Scheduler (one-time schedules, no polling).

scheduler_handler  EventBridge rule on task.created / rescheduled / cancelled / completed /
                   reassigned: (re)creates or deletes the task's one-time schedules.
fire_handler       target of each schedule: if the task is still open at the same time,
                   marks reminder_sent_at and emits task.reminder_due (the messaging module
                   sends the WhatsApp / email in the next milestone).

When: server /reminders {appointment_minutes_before: [1440, 60], ...}
On/off: config.settings 'reminders' {"appointment": true, "virtual_meeting": true}
"""

import datetime as _dt
import json
import os

from crm_shared.config import get_compiled, setting
from crm_shared.db import default_db
from crm_shared.log import log

GROUP = os.environ.get("SCHEDULE_GROUP", "default")
TARGET_ARN = os.environ.get("REMINDER_FUNCTION_ARN", "")
ROLE_ARN = os.environ.get("SCHEDULER_ROLE_ARN", "")
REMINDED_TYPES = ("appointment", "virtual_meeting")
DEFAULT_MINUTES = {"appointment": [1440, 60], "virtual_meeting": [60, 10]}


def schedule_name(task_id, minutes):
    return f"r-{task_id}-{minutes}"


def _delete_all(client, task_id, minutes_options):
    for m in sorted(set(minutes_options)):
        try:
            client.delete_schedule(Name=schedule_name(task_id, m), GroupName=GROUP)
        except client.exceptions.ResourceNotFoundException:
            pass


def _parse(ts):
    return _dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00").replace(" ", "T", 1))


def plan_reminders(task, server_config, enabled, now=None):
    """[(minutes_before, fire_at_utc)] for reminders still in the future."""
    if task.get("type") not in REMINDED_TYPES or task.get("status") != "open" or not task.get("due_at"):
        return []
    if not enabled.get(task["type"], True):
        return []
    minutes = (server_config.get("reminders") or {}).get(f"{task['type']}_minutes_before") \
        or DEFAULT_MINUTES[task["type"]]
    due = _parse(task["due_at"]).astimezone(_dt.timezone.utc)
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return [(m, due - _dt.timedelta(minutes=m)) for m in sorted(set(minutes), reverse=True)
            if due - _dt.timedelta(minutes=m) > now + _dt.timedelta(minutes=1)]


def scheduler_handler(event, context=None, db=None, client=None):
    d = event.get("detail") or {}
    task_id, tenant_id = d.get("task_id"), d.get("tenant_id")
    if not task_id or not tenant_id:
        return {"skipped": True}
    if client is None:
        import boto3
        client = boto3.client("scheduler")
    db = db or default_db()
    with db.transaction(tenant_id=tenant_id) as tx:
        task = tx.one("SELECT id, type, status, due_at FROM tasks.tasks WHERE id = :id::uuid", id=task_id)
        server = get_compiled(tx, tenant_id, "server")
        enabled = setting(tx, tenant_id, "reminders", default={}) or {}
    all_minutes = [m for t in REMINDED_TYPES
                   for m in ((server.get("reminders") or {}).get(f"{t}_minutes_before") or DEFAULT_MINUTES[t])]
    _delete_all(client, task_id, all_minutes)  # simplest correct way to handle reschedules
    if not task:
        return {"created": 0}
    created = 0
    for minutes, fire_at in plan_reminders(task, server, enabled):
        client.create_schedule(
            Name=schedule_name(task_id, minutes), GroupName=GROUP,
            ScheduleExpression=f"at({fire_at.strftime('%Y-%m-%dT%H:%M:%S')})", ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode": "OFF"}, ActionAfterCompletion="DELETE",
            Target={"Arn": TARGET_ARN, "RoleArn": ROLE_ARN, "Input": json.dumps({
                "tenant_id": tenant_id, "task_id": task_id, "minutes": minutes, "due_at": str(task["due_at"])})})
        created += 1
    log("reminders_scheduled", task_id=task_id, created=created)
    return {"created": created}


def fire_handler(event, context=None, db=None):
    tenant_id, task_id = event["tenant_id"], event["task_id"]
    db = db or default_db()
    with db.transaction(tenant_id=tenant_id) as tx:
        first = tx.one(
            "INSERT INTO platform.webhook_events (provider, event_id, payload) VALUES ('scheduler', :e, :p::jsonb)"
            " ON CONFLICT (provider, event_id) DO NOTHING RETURNING id",
            e=f"{task_id}:{event['minutes']}:{event['due_at']}", p=event)
        if not first:
            return {"duplicate": True}
        task = tx.one(
            "SELECT id, lead_id, owner_user_id, type, due_at FROM tasks.tasks"
            " WHERE id = :id::uuid AND status = 'open' AND due_at = :due::timestamptz",
            id=task_id, due=event["due_at"])
        if not task:
            return {"stale": True}  # cancelled, done or moved since the schedule was made
        tx.execute("UPDATE tasks.tasks SET reminder_sent_at = now() WHERE id = :id::uuid", id=task_id)
        tx.execute(
            "INSERT INTO platform.outbox (tenant_id, topic, payload) VALUES (:t::uuid, 'task.reminder_due', :p::jsonb)",
            t=tenant_id, p={"task_id": task_id, "lead_id": str(task["lead_id"]) if task["lead_id"] else None,
                            "owner_user_id": str(task["owner_user_id"]) if task["owner_user_id"] else None,
                            "type": task["type"], "due_at": str(task["due_at"]), "minutes_before": event["minutes"]})
    log("reminder_due", task_id=task_id, minutes=event["minutes"])
    return {"reminded": True}
