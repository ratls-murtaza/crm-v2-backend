"""Parent / student portal. Every request runs with app.lead_id set, so Row-Level Security
returns only the rows of the enquiry the person is linked to (scope 'self').

GET   /v1/portal/profile         the enquiry and its students     portal.profile.view
PATCH /v1/portal/profile         edit contact details             portal.profile.edit
GET   /v1/portal/appointments    upcoming and past appointments   portal.appointments.view
POST  /v1/portal/appointments    book an appointment              portal.appointments.book

X-Lead-Id picks the enquiry when a parent is linked to more than one.
"""

import datetime as _dt

from crm_shared.domain import add_journey, load_lead, parse_time, refresh_next_task_at
from crm_shared.errors import ValidationFailed
from crm_shared.http import Router, make_handler
from crm_shared.phone import to_e164

router = Router()
PROFILE_FIELDS = ("first_name", "last_name", "email", "alt_phone", "pincode")
BOOKABLE = ("appointment", "virtual_meeting")


def _profile(req):
    lead = load_lead(req.tx, req.lead_id, include_archived=False)
    students = req.tx.query(
        "SELECT id, full_name, grade, board, date_of_birth, current_school, token_no FROM leads.students"
        " WHERE lead_id = :l::uuid ORDER BY position", l=lead["id"])
    stages = {s["id"]: s["name"] for s in (req.tx.one(
        "SELECT config->'stages' AS data FROM config.compiled WHERE tenant_id = :t::uuid AND doc = 'ui'"
        " ORDER BY version DESC LIMIT 1", t=req.tenant_id) or {}).get("data") or []}
    return {
        "lead_id": lead["id"], "first_name": lead["first_name"], "last_name": lead["last_name"],
        "phone": lead["phone"], "alt_phone": lead["alt_phone"], "email": lead["email"],
        "pincode": lead["pincode"], "stage": stages.get(lead["stage"], lead["stage"]), "students": students,
    }, lead


@router.route("GET /v1/portal/profile", action="portal.profile.view")
def get_profile(req):
    req.check("portal.profile.view")
    return _profile(req)[0]


@router.route("PATCH /v1/portal/profile", action="portal.profile.edit")
def edit_profile(req):
    req.check("portal.profile.edit")
    _, lead = _profile(req)
    b = req.body
    unknown = sorted(set(b) - set(PROFILE_FIELDS))
    if unknown:
        raise ValidationFailed("FIELD_NOT_EDITABLE", "Some fields can't be changed here",
                               details={k: "not editable" for k in unknown})
    sets, params = [], {"id": lead["id"]}
    for key in PROFILE_FIELDS:
        if key in b:
            value = to_e164(b[key]) if key == "alt_phone" else b[key]
            if key == "first_name" and not value:
                raise ValidationFailed("MISSING_FIELD", "first_name is required", details={key: "is required"})
            if value is not None and (not isinstance(value, str) or len(value) > 200):
                raise ValidationFailed("INVALID_FIELD", f"{key} is not valid", details={key: "invalid"})
            sets.append(f"{key} = :{key}")
            params[key] = value
    if sets:
        req.tx.execute(f"UPDATE leads.leads SET {', '.join(sets)} WHERE id = :id::uuid", **params)
        add_journey(req, lead, "PORTAL_PROFILE_UPDATED", "Details updated by parent", data={"fields": sorted(b)})
        req.emit("lead.updated", {"lead_id": str(lead["id"]), "fields": sorted(b), "via": "portal"})
    return _profile(req)[0]


@router.route("GET /v1/portal/appointments", action="portal.appointments.view")
def list_appointments(req):
    req.check("portal.appointments.view")
    return {"items": req.tx.query(
        "SELECT id, type, status, due_at, duration_min, meet_link, student_id FROM tasks.tasks"
        " WHERE lead_id = :l::uuid AND type = ANY(ARRAY['appointment','virtual_meeting'])"
        " ORDER BY due_at DESC LIMIT 50", l=req.lead_id)}


@router.route("POST /v1/portal/appointments", action="portal.appointments.book")
def book_appointment(req):
    req.check("portal.appointments.book")
    _, lead = _profile(req)
    b = req.body
    kind = b.get("type", "appointment")
    if kind not in BOOKABLE:
        raise ValidationFailed("INVALID_FIELD", "type must be appointment or virtual_meeting", details={"type": "invalid"})
    due_at = parse_time(b.get("due_at"), "due_at", required=True)
    if due_at <= _dt.datetime.now(_dt.timezone.utc):
        raise ValidationFailed("INVALID_TIME", "Pick a time in the future", details={"due_at": "in the past"})
    student_id = b.get("student_id")
    if student_id and not req.tx.one("SELECT 1 AS ok FROM leads.students WHERE id = :s::uuid AND lead_id = :l::uuid",
                                      s=student_id, l=lead["id"]):
        raise ValidationFailed("INVALID_FIELD", "Unknown student", details={"student_id": "invalid"})
    open_count = req.tx.value("SELECT count(*) AS n FROM tasks.tasks WHERE lead_id = :l::uuid AND status = 'open'"
                              " AND type = ANY(ARRAY['appointment','virtual_meeting']) AND created_by = :u::uuid",
                              l=lead["id"], u=req.user_id)
    if open_count >= 3:
        raise ValidationFailed("TOO_MANY_BOOKINGS", "You already have 3 upcoming appointments")
    task = req.tx.one(
        "INSERT INTO tasks.tasks (tenant_id, branch_id, owner_user_id, lead_id, student_id, type, title, due_at,"
        " duration_min, created_by) VALUES (:t::uuid, :b::uuid, :o::uuid, :l::uuid, :s::uuid, :ty,"
        " 'Booked by parent', :due::timestamptz, :dur, :u::uuid)"
        " RETURNING id, type, status, due_at, duration_min, owner_user_id, branch_id, lead_id",
        t=req.tenant_id, b=lead["branch_id"], o=lead["owner_user_id"], l=lead["id"], s=student_id, ty=kind,
        due=due_at, dur=b.get("duration_min") if isinstance(b.get("duration_min"), int) else 30, u=req.user_id)
    refresh_next_task_at(req.tx, lead["id"])
    add_journey(req, lead, "PORTAL_APPOINTMENT_BOOKED", "Appointment booked by parent", task_id=task["id"],
                data={"due_at": str(due_at)})
    req.emit("task.created", {"task_id": str(task["id"]), "lead_id": str(lead["id"]), "type": kind,
                              "status": "open", "branch_id": str(lead["branch_id"]),
                              "owner_user_id": str(lead["owner_user_id"]) if lead["owner_user_id"] else None,
                              "due_at": str(task["due_at"]), "via": "portal"})
    return 201, {k: task[k] for k in ("id", "type", "status", "due_at", "duration_min")}


handler = make_handler(router)
