"""Small helpers shared by the leads, tasks and portal modules."""

import datetime as _dt
import uuid

from .errors import BadRequest, NotFound, ValidationFailed

LEAD_COLUMNS = (
    "id, tenant_id, branch_id, owner_user_id, first_name, last_name, phone, alt_phone, email, source,"
    " source_date, stage, tags, pincode, custom, last_contacted_at, next_task_at, busy_count,"
    " no_interest_count, reenquiry_count, whatsapp_window_until, whatsapp_opt_out_at, email_opt_out_at,"
    " archived_at, created_at, updated_at, created_by")

TASK_COLUMNS = (
    "id, branch_id, owner_user_id, lead_id, student_id, type, status, title, due_at, duration_min,"
    " meet_link, calendar_event_id, auto_created, created_by_event, outcome_key, outcome_note,"
    " completed_at, completed_by, reminder_sent_at, created_at, updated_at, created_by")

TASK_TYPES = ("call", "appointment", "virtual_meeting", "follow_up")


def as_uuid(value, field):
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise ValidationFailed("INVALID_ID", f"{field} is not a valid id", details={field: "not a uuid"})


def parse_time(value, field, required=False):
    if value in (None, ""):
        if required:
            raise ValidationFailed("MISSING_FIELD", f"{field} is required", details={field: "is required"})
        return None
    try:
        t = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValidationFailed("INVALID_TIME", f"{field} must be an ISO date-time", details={field: "invalid"})
    if t.tzinfo is None:
        raise ValidationFailed("INVALID_TIME", f"{field} needs a time zone, e.g. +05:30", details={field: "no tz"})
    return t


def load_lead(tx, lead_id, include_archived=True):
    lead_id = as_uuid(lead_id, "lead_id")
    row = tx.one(f"SELECT {LEAD_COLUMNS} FROM leads.leads WHERE id = :id::uuid", id=lead_id)
    if not row or (row["archived_at"] and not include_archived):
        raise NotFound("LEAD_NOT_FOUND")
    return row


def load_task(tx, task_id):
    task_id = as_uuid(task_id, "task_id")
    row = tx.one(f"SELECT {TASK_COLUMNS} FROM tasks.tasks WHERE id = :id::uuid", id=task_id)
    if not row:
        raise NotFound("TASK_NOT_FOUND")
    return row


def add_journey(req, lead, event_key, title, description=None, stage_before=None, stage_after=None,
                task_id=None, data=None):
    req.tx.execute(
        "INSERT INTO leads.journey_events (tenant_id, lead_id, branch_id, event_key, title, description,"
        " stage_before, stage_after, actor_user_id, task_id, data, created_by)"
        " VALUES (:t::uuid, :l::uuid, :b::uuid, :k, :ti, :d, :sb, :sa, :u::uuid, :task::uuid, :data::jsonb, :u::uuid)",
        t=req.tenant_id, l=lead["id"], b=lead["branch_id"], k=event_key, ti=title, d=description,
        sb=stage_before, sa=stage_after, u=req.user_id, task=task_id, data=data or {})


def refresh_next_task_at(tx, lead_id):
    if lead_id:
        tx.execute(
            "UPDATE leads.leads SET next_task_at = (SELECT min(due_at) FROM tasks.tasks"
            "  WHERE lead_id = :l::uuid AND status = 'open' AND due_at IS NOT NULL) WHERE id = :l::uuid",
            l=lead_id)


def staff_at_branch(tx, user_id, branch_id):
    """Active staff user with a membership at the branch (or tenant-wide)?"""
    row = tx.one(
        "SELECT 1 AS ok FROM identity.users u JOIN identity.memberships m ON m.user_id = u.id"
        " JOIN identity.roles r ON r.id = m.role_id AND NOT r.is_portal"
        " WHERE u.id = :u::uuid AND u.active AND u.deleted_at IS NULL"
        "   AND (m.branch_id IS NULL OR m.branch_id = :b::uuid) LIMIT 1",
        u=user_id, b=branch_id)
    return bool(row)


def require_staff_at_branch(tx, user_id, branch_id, field="owner_user_id"):
    if not staff_at_branch(tx, user_id, branch_id):
        raise ValidationFailed("OWNER_NOT_AT_BRANCH", "That user doesn't work at this branch",
                               details={field: "not active staff at the branch"})


def stage_ids(ui_config):
    return {s.get("id") for s in (ui_config or {}).get("stages") or [] if isinstance(s, dict)}


def check_stage(ui_config, stage):
    if stage is None:
        return
    if not isinstance(stage, int) or isinstance(stage, bool):
        raise ValidationFailed("INVALID_STAGE", "stage must be a stage id", details={"stage": "not a number"})
    ids = stage_ids(ui_config)
    if ids and stage not in ids:
        raise ValidationFailed("INVALID_STAGE", "Unknown stage", details={"stage": "unknown"})


def page_args(query, default=25, maximum=100):
    try:
        limit = min(max(int(query.get("limit", default)), 1), maximum)
        offset = max(int(query.get("cursor", 0)), 0)
    except ValueError:
        raise BadRequest("INVALID_PAGING")
    return limit, offset
