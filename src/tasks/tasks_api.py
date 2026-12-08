"""Tasks API. Calls, follow-ups, appointments and virtual meetings are all tasks.

GET    /v1/tasks                     list with filters           tasks.view
POST   /v1/tasks                     create / book               tasks.create
GET    /v1/tasks/{id}                one task                    tasks.view
PATCH  /v1/tasks/{id}                reschedule, edit            tasks.edit
POST   /v1/tasks/{id}/complete       done, with an outcome       tasks.complete
POST   /v1/tasks/{id}/cancel         cancel                      tasks.edit
POST   /v1/tasks/{id}/reassign       give to someone else        tasks.distribute

Reminders: task.created / task.rescheduled / task.cancelled / task.completed events go
through the outbox to EventBridge; the reminder scheduler worker manages the one-time
EventBridge Scheduler entries.
"""

from crm_shared.domain import (TASK_COLUMNS, TASK_TYPES, add_journey, as_uuid, load_lead, load_task, page_args,
                               parse_time, refresh_next_task_at, require_staff_at_branch)
from crm_shared.errors import BadRequest, Conflict, ValidationFailed
from crm_shared.http import Router, make_handler

router = Router()
TIMED_TYPES = ("appointment", "virtual_meeting")
CONTACT_TYPES = ("call", "appointment", "virtual_meeting")


def _event_payload(task):
    return {"task_id": str(task["id"]), "lead_id": str(task["lead_id"]) if task["lead_id"] else None,
            "type": task["type"], "status": task["status"], "branch_id": str(task["branch_id"]),
            "owner_user_id": str(task["owner_user_id"]) if task["owner_user_id"] else None,
            "due_at": str(task["due_at"]) if task["due_at"] else None}


def _validate_duration(value):
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 24 * 60:
        raise ValidationFailed("INVALID_FIELD", "duration_min must be 1-1440", details={"duration_min": "invalid"})
    return value


def _open_task(req, action):
    task = load_task(req.tx, req.path["id"])
    req.check(action, branch=task["branch_id"], owner=task["owner_user_id"], record_id=task["id"])
    if task["status"] != "open":
        raise Conflict("TASK_NOT_OPEN", f"This task is already {task['status']}")
    return task


@router.route("GET /v1/tasks", action="tasks.view")
def list_tasks(req):
    q = req.query
    acl_sql, params = req.list_filter("tasks.view")
    where = [acl_sql]
    limit, offset = page_args(q, default=50)
    branch = q.get("branch_id") or req.branch_id
    if branch:
        where.append("branch_id = :branch::uuid")
        params["branch"] = as_uuid(branch, "branch_id")
    status = q.get("status", "open")
    if status != "any":
        statuses = status.split(",")
        if any(s not in ("open", "done", "cancelled", "missed") for s in statuses):
            raise BadRequest("INVALID_FILTER", "unknown status")
        params["statuses"] = statuses
        where.append("status = ANY(ARRAY(SELECT jsonb_array_elements_text(:statuses::jsonb)))")
    if q.get("type"):
        types = q["type"].split(",")
        if any(t not in TASK_TYPES for t in types):
            raise BadRequest("INVALID_FILTER", "unknown type")
        params["types"] = types
        where.append("type = ANY(ARRAY(SELECT jsonb_array_elements_text(:types::jsonb)))")
    if q.get("owner_user_id"):
        params["owner"] = req.user_id if q["owner_user_id"] == "me" else as_uuid(q["owner_user_id"], "owner_user_id")
        where.append("owner_user_id = :owner::uuid")
    if q.get("lead_id"):
        params["lead"] = as_uuid(q["lead_id"], "lead_id")
        where.append("lead_id = :lead::uuid")
    if q.get("due_from"):
        params["df"] = parse_time(q["due_from"], "due_from")
        where.append("due_at >= :df::timestamptz")
    if q.get("due_to"):
        params["dt"] = parse_time(q["due_to"], "due_to")
        where.append("due_at < :dt::timestamptz")
    if q.get("overdue") == "true":
        where.append("status = 'open' AND due_at < now()")
    params.update(limit=limit + 1, offset=offset)
    rows = req.tx.query(
        f"SELECT {TASK_COLUMNS} FROM tasks.tasks WHERE {' AND '.join(where)}"
        f" ORDER BY due_at ASC NULLS LAST, id LIMIT :limit OFFSET :offset", **params)
    more = len(rows) > limit
    return {"items": rows[:limit], "next_cursor": str(offset + limit) if more else None}


@router.route("POST /v1/tasks", action="tasks.create")
def create_task(req):
    b = req.body
    task_type = b.get("type")
    if task_type not in TASK_TYPES:
        raise ValidationFailed("INVALID_FIELD", f"type must be one of {', '.join(TASK_TYPES)}", details={"type": "invalid"})
    lead = None
    if b.get("lead_id"):
        lead = load_lead(req.tx, b["lead_id"], include_archived=False)
        req.check("leads.view", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
        branch_id = str(lead["branch_id"])
    else:
        branch_id = as_uuid(b.get("branch_id") or req.branch_id, "branch_id")
        if not branch_id:
            raise ValidationFailed("MISSING_FIELD", "branch_id or lead_id is required", details={"branch_id": "required"})
    student_id = as_uuid(b.get("student_id"), "student_id")
    if student_id and not (lead and req.tx.one(
            "SELECT 1 AS ok FROM leads.students WHERE id = :s::uuid AND lead_id = :l::uuid", s=student_id, l=lead["id"])):
        raise ValidationFailed("INVALID_FIELD", "student_id must belong to the lead", details={"student_id": "invalid"})
    req.check("tasks.create", branch=branch_id)
    owner = as_uuid(b.get("owner_user_id"), "owner_user_id") or req.user_id
    if owner != req.user_id:
        req.check("tasks.distribute", branch=branch_id)
        require_staff_at_branch(req.tx, owner, branch_id)
    due_at = parse_time(b.get("due_at"), "due_at", required=task_type in TIMED_TYPES)
    title = b.get("title")
    if title is not None and (not isinstance(title, str) or len(title) > 200):
        raise ValidationFailed("INVALID_FIELD", "title must be up to 200 characters", details={"title": "invalid"})
    task = req.tx.one(
        f"INSERT INTO tasks.tasks (tenant_id, branch_id, owner_user_id, lead_id, student_id, type, title, due_at,"
        f" duration_min, meet_link, created_by)"
        f" VALUES (:t::uuid, :b::uuid, :o::uuid, :l::uuid, :s::uuid, :ty, :ti, :due::timestamptz, :dur, :ml, :u::uuid)"
        f" RETURNING {TASK_COLUMNS}",
        t=req.tenant_id, b=branch_id, o=owner, l=lead["id"] if lead else None, s=student_id, ty=task_type,
        ti=title, due=due_at, dur=_validate_duration(b.get("duration_min")), ml=b.get("meet_link"), u=req.user_id)
    if lead:
        refresh_next_task_at(req.tx, lead["id"])
        add_journey(req, lead, "TASK_CREATED", f"{task_type.replace('_', ' ').capitalize()} scheduled",
                    task_id=task["id"], data={"due_at": str(due_at) if due_at else None})
    req.emit("task.created", _event_payload(task))
    return 201, task


@router.route("GET /v1/tasks/{id}", action="tasks.view")
def get_task(req):
    task = load_task(req.tx, req.path["id"])
    req.check("tasks.view", branch=task["branch_id"], owner=task["owner_user_id"], record_id=task["id"])
    return task


@router.route("PATCH /v1/tasks/{id}", action="tasks.edit")
def update_task(req):
    task = _open_task(req, "tasks.edit")
    b = req.body
    sets, params = [], {"id": task["id"]}
    if "due_at" in b:
        sets.append("due_at = :due::timestamptz, reminder_sent_at = NULL")
        params["due"] = parse_time(b["due_at"], "due_at", required=task["type"] in TIMED_TYPES)
    if "title" in b:
        sets.append("title = :title")
        params["title"] = b["title"]
    if "duration_min" in b:
        sets.append("duration_min = :dur")
        params["dur"] = _validate_duration(b["duration_min"])
    if "meet_link" in b:
        sets.append("meet_link = :ml")
        params["ml"] = b["meet_link"]
    if not sets:
        raise BadRequest("NOTHING_TO_UPDATE")
    row = req.tx.one(f"UPDATE tasks.tasks SET {', '.join(sets)} WHERE id = :id::uuid RETURNING {TASK_COLUMNS}", **params)
    if "due_at" in b:
        refresh_next_task_at(req.tx, row["lead_id"])
        if row["lead_id"]:
            add_journey(req, load_lead(req.tx, row["lead_id"]), "TASK_RESCHEDULED", "Task rescheduled",
                        task_id=row["id"], data={"from": str(task["due_at"]), "to": str(row["due_at"])})
        req.emit("task.rescheduled", _event_payload(row))
    return row


@router.route("POST /v1/tasks/{id}/complete", action="tasks.complete")
def complete_task(req):
    task = _open_task(req, "tasks.complete")
    b = req.body
    outcome = b.get("outcome_key")
    if outcome is not None and (not isinstance(outcome, str) or len(outcome) > 100):
        raise ValidationFailed("INVALID_FIELD", "outcome_key must be text", details={"outcome_key": "invalid"})
    row = req.tx.one(
        f"UPDATE tasks.tasks SET status = 'done', completed_at = now(), completed_by = :u::uuid,"
        f" outcome_key = :ok, outcome_note = :on WHERE id = :id::uuid RETURNING {TASK_COLUMNS}",
        u=req.user_id, ok=outcome, on=b.get("outcome_note"), id=task["id"])
    if row["lead_id"]:
        if row["type"] in CONTACT_TYPES:
            req.tx.execute("UPDATE leads.leads SET last_contacted_at = now() WHERE id = :l::uuid", l=row["lead_id"])
        refresh_next_task_at(req.tx, row["lead_id"])
        add_journey(req, load_lead(req.tx, row["lead_id"]), "TASK_DONE",
                    f"{row['type'].replace('_', ' ').capitalize()} completed", description=row["outcome_note"],
                    task_id=row["id"], data={"outcome_key": outcome})
    # The rules engine (server /logic, next milestone) decides the follow-up task from the outcome.
    req.emit("task.completed", {**_event_payload(row), "outcome_key": outcome})
    return row


@router.route("POST /v1/tasks/{id}/cancel", action="tasks.edit")
def cancel_task(req):
    task = _open_task(req, "tasks.edit")
    row = req.tx.one(f"UPDATE tasks.tasks SET status = 'cancelled' WHERE id = :id::uuid RETURNING {TASK_COLUMNS}",
                     id=task["id"])
    if row["lead_id"]:
        refresh_next_task_at(req.tx, row["lead_id"])
        add_journey(req, load_lead(req.tx, row["lead_id"]), "TASK_CANCELLED", "Task cancelled",
                    description=req.body.get("reason"), task_id=row["id"])
    req.emit("task.cancelled", _event_payload(row))
    return row


@router.route("POST /v1/tasks/{id}/reassign", action="tasks.distribute")
def reassign_task(req):
    task = _open_task(req, "tasks.distribute")
    owner = as_uuid(req.body.get("owner_user_id"), "owner_user_id")
    if not owner:
        raise ValidationFailed("MISSING_FIELD", "owner_user_id is required", details={"owner_user_id": "required"})
    require_staff_at_branch(req.tx, owner, task["branch_id"])
    row = req.tx.one(f"UPDATE tasks.tasks SET owner_user_id = :o::uuid WHERE id = :id::uuid RETURNING {TASK_COLUMNS}",
                     o=owner, id=task["id"])
    req.emit("task.reassigned", _event_payload(row))
    return row


handler = make_handler(router)
