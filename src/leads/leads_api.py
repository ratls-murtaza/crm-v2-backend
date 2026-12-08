"""Leads (enquiries) API.

GET    /v1/leads                          list with filters          leads.view
POST   /v1/leads                          create (with students)     leads.create
GET    /v1/leads/{id}                     one enquiry + students     leads.view
PATCH  /v1/leads/{id}                     edit, change stage         leads.edit
POST   /v1/leads/{id}/archive             archive                    leads.delete
POST   /v1/leads/{id}/restore             un-archive                 leads.delete
POST   /v1/leads/{id}/reassign            new owner / branch         leads.reassign
POST   /v1/leads/{id}/notes               add a note                 leads.edit
GET    /v1/leads/{id}/journey             timeline                   leads.view
POST   /v1/leads/{id}/students            add a student              leads.edit
PATCH  /v1/leads/{id}/students/{sid}      edit a student             leads.edit
"""

import re

from crm_shared.config import get_compiled, list_values
from crm_shared.access import mask_email, mask_phone
from crm_shared.db import text_list
from crm_shared.domain import (LEAD_COLUMNS, add_journey, as_uuid, check_stage, load_lead, page_args,
                               parse_time, require_staff_at_branch)
from crm_shared.errors import BadRequest, Conflict, NotFound, ValidationFailed
from crm_shared.fields import custom_definitions, validate_custom
from crm_shared.http import Router, make_handler
from crm_shared.phone import to_e164

router = Router()

LEAD_CORE = {"first_name", "last_name", "phone", "alt_phone", "email", "source", "source_date", "stage",
             "tags", "pincode", "custom", "branch_id", "owner_user_id"}
STUDENT_CORE = {"full_name", "grade", "board", "date_of_birth", "current_school", "position", "custom"}
EDITABLE = ("first_name", "last_name", "phone", "alt_phone", "email", "source", "stage", "tags", "pincode")
_CUSTOM_KEY = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
SORTS = {"created_at", "updated_at", "last_contacted_at", "next_task_at", "first_name"}


# -- helpers -------------------------------------------------------------------------------
def _ui(req):
    return get_compiled(req.tx, req.tenant_id, "ui")


def _options(req, branch_id):
    cache = {}

    def options_for(list_key):
        if list_key not in cache:
            cache[list_key] = {r["value"] for r in list_values(req.tx, req.tenant_id, list_key, branch_id)}
        return cache[list_key]
    return options_for


def _clean_text(body, key, max_len=200, required=False):
    v = body.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ValidationFailed("MISSING_FIELD", f"{key} is required", details={key: "is required"})
        return None
    if not isinstance(v, str) or len(v) > max_len:
        raise ValidationFailed("INVALID_FIELD", f"{key} must be text up to {max_len} characters", details={key: "invalid"})
    return v.strip()


def _tags(value):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(t, str) and 0 < len(t) <= 50 for t in value):
        raise ValidationFailed("INVALID_FIELD", "tags must be a list of short strings", details={"tags": "invalid"})
    return sorted(set(value))


def present(req, lead):
    """Step 6: masking. Full phone/email only with leads.view_phone / leads.view_email."""
    out = dict(lead)
    out.pop("tenant_id", None)
    if not req.can("leads.view_phone", lead["branch_id"]):
        out["phone"], out["alt_phone"] = mask_phone(lead["phone"]), mask_phone(lead["alt_phone"])
        out["phone_masked"] = True
    if not req.can("leads.view_email", lead["branch_id"]):
        out["email"] = mask_email(lead["email"])
        out["email_masked"] = True
    return out


def _students(req, lead_id):
    return req.tx.query(
        "SELECT id, position, full_name, grade, board, date_of_birth, current_school, token_no, custom"
        " FROM leads.students WHERE lead_id = :l::uuid ORDER BY position, created_at", l=lead_id)


def _student_values(req, body, branch_id, creating):
    full_name = _clean_text(body, "full_name", required=creating)
    defs = custom_definitions(_ui(req), "student", STUDENT_CORE)
    options_for = _options(req, branch_id)
    grade = _clean_text(body, "grade", 100)
    if grade is not None:
        grade_def = ((_ui(req).get("fields") or {}).get("grade") or {})
        if grade_def.get("options_from") and grade not in options_for(grade_def["options_from"]):
            raise ValidationFailed("INVALID_FIELDS", "Unknown grade", details={"grade": "is not one of the options"})
    dob = body.get("date_of_birth")
    if dob is not None and not (isinstance(dob, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", dob)):
        raise ValidationFailed("INVALID_FIELD", "date_of_birth must be YYYY-MM-DD", details={"date_of_birth": "invalid"})
    return {
        "full_name": full_name, "grade": grade, "board": _clean_text(body, "board", 50),
        "date_of_birth": dob, "current_school": _clean_text(body, "current_school"),
        "custom": validate_custom(body.get("custom"), defs, options_for, creating),
    }


def _insert_student(req, lead, values, position):
    return req.tx.one(
        "INSERT INTO leads.students (tenant_id, lead_id, position, full_name, grade, board, date_of_birth,"
        " current_school, custom, created_by)"
        " VALUES (:t::uuid, :l::uuid, :p, :n, :g, :b, :dob::date, :cs, :c::jsonb, :u::uuid) RETURNING id",
        t=req.tenant_id, l=lead["id"], p=position, n=values["full_name"], g=values["grade"], b=values["board"],
        dob=values["date_of_birth"], cs=values["current_school"], c=values["custom"] or {}, u=req.user_id)["id"]


def _duplicate_phone(req, phone):
    row = req.tx.one("SELECT id, branch_id, owner_user_id FROM leads.leads WHERE phone = :p", p=phone)
    if not row:
        return
    details = {"phone": "already belongs to an enquiry"}
    if req.can_see("leads.view", row["branch_id"], row["owner_user_id"]):  # only reveal it to someone who may open it
        details["lead_id"] = str(row["id"])
    raise Conflict("DUPLICATE_PHONE", "An enquiry with this phone number already exists", details=details)


# -- routes -------------------------------------------------------------------------------
@router.route("GET /v1/leads", action="leads.view")
def list_leads(req):
    q = req.query
    acl_sql, params = req.list_filter("leads.view")
    where = [acl_sql]
    limit, offset = page_args(q)

    branch = q.get("branch_id") or req.branch_id
    if branch:
        where.append("branch_id = :branch::uuid")
        params["branch"] = as_uuid(branch, "branch_id")
    if q.get("archived") == "true":
        where.append("archived_at IS NOT NULL")
    else:
        where.append("archived_at IS NULL")
    if q.get("stage"):
        try:
            params["stages"] = [int(s) for s in q["stage"].split(",")]
        except ValueError:
            raise BadRequest("INVALID_FILTER", "stage must be numbers")
        where.append("stage = ANY(ARRAY(SELECT jsonb_array_elements_text(:stages::jsonb))::smallint[])")
    if q.get("source"):
        params["sources"] = q["source"].split(",")
        where.append(f"source = ANY({text_list('sources')})")
    if q.get("owner_user_id"):
        params["owner"] = req.user_id if q["owner_user_id"] == "me" else as_uuid(q["owner_user_id"], "owner_user_id")
        where.append("owner_user_id = :owner::uuid")
    if q.get("unassigned") == "true":
        where.append("owner_user_id IS NULL")
    if q.get("tag"):
        params["tags"] = q["tag"].split(",")
        where.append(f"tags @> {text_list('tags')}")
    if q.get("created_from"):
        params["cf"] = parse_time(q["created_from"], "created_from")
        where.append("created_at >= :cf::timestamptz")
    if q.get("created_to"):
        params["ct"] = parse_time(q["created_to"], "created_to")
        where.append("created_at < :ct::timestamptz")
    if q.get("not_contacted_days"):
        try:
            params["ncd"] = int(q["not_contacted_days"])
        except ValueError:
            raise BadRequest("INVALID_FILTER")
        where.append("COALESCE(last_contacted_at, created_at) < now() - make_interval(days => :ncd)")
    if q.get("q"):
        term = q["q"].strip()
        digits = re.sub(r"\D", "", term)
        params["term"] = f"%{term}%"
        parts = ["(first_name || ' ' || COALESCE(last_name, '')) ILIKE :term", "email ILIKE :term"]
        if len(digits) >= 4:
            params["digits"] = f"%{digits}"
            parts.append("phone LIKE :digits")
        where.append("(" + " OR ".join(parts) + ")")
    n = 0
    for key, value in q.items():  # custom field filters: custom.grade=Grade 1
        if key.startswith("custom."):
            field = key[7:]
            if not _CUSTOM_KEY.match(field):
                raise BadRequest("INVALID_FILTER", f"bad custom field {field}")
            n += 1
            params[f"cf{n}"] = {field: value}
            where.append(f"custom @> :cf{n}::jsonb")

    sort = q.get("sort", "created_at")
    if sort not in SORTS:
        raise BadRequest("INVALID_SORT")
    direction = "ASC" if q.get("order") == "asc" else "DESC"
    params.update(limit=limit + 1, offset=offset)
    rows = req.tx.query(
        f"SELECT {LEAD_COLUMNS} FROM leads.leads WHERE {' AND '.join(where)}"
        f" ORDER BY {sort} {direction} NULLS LAST, id {direction} LIMIT :limit OFFSET :offset", **params)
    more = len(rows) > limit
    out = {"items": [present(req, r) for r in rows[:limit]], "next_cursor": str(offset + limit) if more else None}
    if q.get("count") == "true":
        count_params = {k: v for k, v in params.items() if k not in ("limit", "offset")}
        out["total"] = req.tx.value(f"SELECT count(*) AS n FROM leads.leads WHERE {' AND '.join(where)}", **count_params)
    return out


@router.route("POST /v1/leads", action="leads.create")
def create_lead(req):
    b = req.body
    branch_id = as_uuid(b.get("branch_id") or req.branch_id, "branch_id")
    if not branch_id:
        raise ValidationFailed("MISSING_FIELD", "branch_id is required", details={"branch_id": "is required"})
    if not req.tx.one("SELECT 1 AS ok FROM tenancy.branches WHERE id = :b::uuid AND active", b=branch_id):
        raise ValidationFailed("INVALID_BRANCH", "Unknown branch", details={"branch_id": "unknown"})
    scope = req.check("leads.create", branch=branch_id)

    owner = as_uuid(b.get("owner_user_id"), "owner_user_id") if "owner_user_id" in b else req.user_id
    if owner and owner != req.user_id:
        if scope == "own":  # giving it to someone else is a reassignment
            req.check("leads.reassign", branch=branch_id)
        require_staff_at_branch(req.tx, owner, branch_id)

    ui = _ui(req)
    stage = b.get("stage", 0)
    check_stage(ui, stage)
    phone = to_e164(b.get("phone"))
    alt_phone = to_e164(b.get("alt_phone"))
    if phone:
        _duplicate_phone(req, phone)
    email = _clean_text(b, "email", 254)
    custom = validate_custom(b.get("custom"), custom_definitions(ui, "lead", LEAD_CORE),
                             _options(req, branch_id), creating=True)
    students = b.get("students") or []
    if not isinstance(students, list) or len(students) > 10:
        raise ValidationFailed("INVALID_FIELD", "students must be a list (max 10)", details={"students": "invalid"})
    student_values = [_student_values(req, s if isinstance(s, dict) else {}, branch_id, True) for s in students]

    lead = req.tx.one(
        f"INSERT INTO leads.leads (tenant_id, branch_id, owner_user_id, first_name, last_name, phone, alt_phone,"
        f" email, source, source_date, stage, tags, pincode, custom, created_by)"
        f" VALUES (:t::uuid, :b::uuid, :o::uuid, :fn, :ln, :ph, :aph, :em, :src,"
        f" COALESCE(:sd::timestamptz, now()), :st, {text_list('tags')}, :pin, :c::jsonb, :u::uuid)"
        f" RETURNING {LEAD_COLUMNS}",
        t=req.tenant_id, b=branch_id, o=owner, fn=_clean_text(b, "first_name", required=True),
        ln=_clean_text(b, "last_name"), ph=phone, aph=alt_phone, em=email,
        src=_clean_text(b, "source", 100) or "manual", sd=parse_time(b.get("source_date"), "source_date"),
        st=stage, tags=_tags(b.get("tags")), pin=_clean_text(b, "pincode", 10), c=custom, u=req.user_id)
    for i, values in enumerate(student_values, start=1):
        _insert_student(req, lead, values, i)
    add_journey(req, lead, "CREATED", "Enquiry created", data={"source": lead["source"]}, stage_after=stage)
    req.emit("lead.created", {"lead_id": str(lead["id"]), "branch_id": str(branch_id),
                              "owner_user_id": owner, "source": lead["source"], "stage": stage})
    return 201, {**present(req, lead), "students": _students(req, lead["id"])}


@router.route("GET /v1/leads/{id}", action="leads.view")
def get_lead(req):
    lead = load_lead(req.tx, req.path["id"])
    req.check("leads.view", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
    return {**present(req, lead), "students": _students(req, lead["id"])}


@router.route("PATCH /v1/leads/{id}", action="leads.edit")
def update_lead(req):
    lead = load_lead(req.tx, req.path["id"], include_archived=False)
    req.check("leads.edit", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
    b = req.body
    if "branch_id" in b or "owner_user_id" in b:
        raise BadRequest("USE_REASSIGN", "Change owner or branch with POST /v1/leads/{id}/reassign")
    sets, params = [], {"id": lead["id"]}
    for key in EDITABLE:
        if key not in b:
            continue
        if key in ("phone", "alt_phone"):
            value = to_e164(b[key])
            if key == "phone" and value and value != lead["phone"]:
                _duplicate_phone(req, value)
        elif key == "stage":
            check_stage(_ui(req), b[key])
            value = b[key]
        elif key == "tags":
            sets.append(f"tags = {text_list('tags')}")
            params["tags"] = _tags(b[key])
            continue
        elif key == "first_name":
            value = _clean_text(b, key, required=True)
        else:
            value = _clean_text(b, key, 254 if key == "email" else 200)
        sets.append(f"{key} = :{key}")
        params[key] = value
    if "custom" in b:
        changes = validate_custom(b["custom"], custom_definitions(_ui(req), "lead", LEAD_CORE),
                                  _options(req, lead["branch_id"]), creating=False)
        removed = [k for k, v in changes.items() if v is None]
        kept = {k: v for k, v in changes.items() if v is not None}
        sets.append("custom = (custom || :custom_set::jsonb) - ARRAY(SELECT jsonb_array_elements_text(:custom_del::jsonb))")
        params.update(custom_set=kept, custom_del=removed)
    if not sets:
        raise BadRequest("NOTHING_TO_UPDATE")
    updated = req.tx.one(f"UPDATE leads.leads SET {', '.join(sets)} WHERE id = :id::uuid RETURNING {LEAD_COLUMNS}",
                         **params)
    if "stage" in b and b["stage"] != lead["stage"]:
        add_journey(req, updated, "STAGE_CHANGED", "Stage changed", stage_before=lead["stage"], stage_after=b["stage"])
        req.emit("lead.stage_changed", {"lead_id": str(lead["id"]), "from": lead["stage"], "to": b["stage"]})
    changed = sorted(k for k in b if k != "stage")
    if changed:
        add_journey(req, updated, "UPDATED", "Details updated", data={"fields": changed})
    req.emit("lead.updated", {"lead_id": str(lead["id"]), "fields": sorted(b)})
    return {**present(req, updated), "students": _students(req, lead["id"])}


def _set_archived(req, archived):
    lead = load_lead(req.tx, req.path["id"])
    req.check("leads.delete", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
    if bool(lead["archived_at"]) == archived:
        return present(req, lead)
    row = req.tx.one(
        f"UPDATE leads.leads SET archived_at = {'now()' if archived else 'NULL'} WHERE id = :id::uuid"
        f" RETURNING {LEAD_COLUMNS}", id=lead["id"])
    add_journey(req, row, "ARCHIVED" if archived else "RESTORED", "Enquiry archived" if archived else "Enquiry restored")
    req.emit("lead.archived" if archived else "lead.restored", {"lead_id": str(lead["id"])})
    return present(req, row)


@router.route("POST /v1/leads/{id}/archive", action="leads.delete")
def archive_lead(req):
    return _set_archived(req, True)


@router.route("POST /v1/leads/{id}/restore", action="leads.delete")
def restore_lead(req):
    return _set_archived(req, False)


@router.route("POST /v1/leads/{id}/reassign", action="leads.reassign")
def reassign_lead(req):
    lead = load_lead(req.tx, req.path["id"], include_archived=False)
    req.check("leads.reassign", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
    b = req.body
    new_branch = as_uuid(b.get("branch_id"), "branch_id") or str(lead["branch_id"])
    new_owner = as_uuid(b.get("owner_user_id"), "owner_user_id")
    if new_branch != str(lead["branch_id"]):
        if not req.tx.one("SELECT 1 AS ok FROM tenancy.branches WHERE id = :b::uuid AND active", b=new_branch):
            raise ValidationFailed("INVALID_BRANCH", "Unknown branch", details={"branch_id": "unknown"})
        req.check("leads.reassign", branch=new_branch)  # must also be allowed at the target branch
    if new_owner:
        require_staff_at_branch(req.tx, new_owner, new_branch)
    row = req.tx.one(
        f"UPDATE leads.leads SET branch_id = :b::uuid, owner_user_id = :o::uuid WHERE id = :id::uuid"
        f" RETURNING {LEAD_COLUMNS}", b=new_branch, o=new_owner, id=lead["id"])
    moved = 0
    if b.get("move_open_tasks", True):
        moved = req.tx.execute(
            "UPDATE tasks.tasks SET owner_user_id = :o::uuid, branch_id = :b::uuid"
            " WHERE lead_id = :l::uuid AND status = 'open'", o=new_owner, b=new_branch, l=lead["id"])
    add_journey(req, row, "REASSIGNED", "Enquiry reassigned", data={
        "from_owner": str(lead["owner_user_id"]) if lead["owner_user_id"] else None, "to_owner": new_owner,
        "from_branch": str(lead["branch_id"]), "to_branch": new_branch, "tasks_moved": moved})
    req.emit("lead.assigned", {"lead_id": str(lead["id"]), "owner_user_id": new_owner, "branch_id": new_branch})
    return present(req, row)


@router.route("POST /v1/leads/{id}/notes", action="leads.edit")
def add_note(req):
    lead = load_lead(req.tx, req.path["id"])
    req.check("leads.edit", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
    text = _clean_text(req.body, "text", 5000, required=True)
    add_journey(req, lead, "NOTE", "Note", description=text)
    return 201, {"ok": True}


@router.route("GET /v1/leads/{id}/journey", action="leads.view")
def journey(req):
    lead = load_lead(req.tx, req.path["id"])
    req.check("leads.view", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
    limit, _ = page_args(req.query, default=50)
    before = parse_time(req.query.get("before"), "before")
    rows = req.tx.query(
        "SELECT id, event_key, title, description, stage_before, stage_after, actor_user_id, task_id, data, created_at"
        " FROM leads.journey_events WHERE lead_id = :l::uuid"
        "   AND (:before::timestamptz IS NULL OR created_at < :before::timestamptz)"
        " ORDER BY created_at DESC, id DESC LIMIT :lim", l=lead["id"], before=before, lim=limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    return {"items": rows, "next_before": str(rows[-1]["created_at"]) if more else None}


@router.route("POST /v1/leads/{id}/students", action="leads.edit")
def add_student(req):
    lead = load_lead(req.tx, req.path["id"], include_archived=False)
    req.check("leads.edit", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
    values = _student_values(req, req.body, lead["branch_id"], creating=True)
    position = req.tx.value("SELECT COALESCE(max(position), 0) + 1 AS p FROM leads.students WHERE lead_id = :l::uuid",
                            l=lead["id"])
    sid = _insert_student(req, lead, values, position)
    add_journey(req, lead, "STUDENT_ADDED", "Student added", description=values["full_name"])
    return 201, next(s for s in _students(req, lead["id"]) if str(s["id"]) == str(sid))


@router.route("PATCH /v1/leads/{id}/students/{student_id}", action="leads.edit")
def update_student(req):
    lead = load_lead(req.tx, req.path["id"], include_archived=False)
    req.check("leads.edit", branch=lead["branch_id"], owner=lead["owner_user_id"], record_id=lead["id"])
    sid = as_uuid(req.path["student_id"], "student_id")
    current = req.tx.one("SELECT id, custom FROM leads.students WHERE id = :s::uuid AND lead_id = :l::uuid",
                         s=sid, l=lead["id"])
    if not current:
        raise NotFound("STUDENT_NOT_FOUND")
    values = _student_values(req, req.body, lead["branch_id"], creating=False)
    sets, params = [], {"s": sid}
    for key in ("full_name", "grade", "board", "current_school"):
        if key in req.body:
            sets.append(f"{key} = :{key}")
            params[key] = values[key]
    if "date_of_birth" in req.body:
        sets.append("date_of_birth = :dob::date")
        params["dob"] = values["date_of_birth"]
    if "custom" in req.body:
        merged = {**(current["custom"] or {}), **values["custom"]}
        sets.append("custom = :custom::jsonb")
        params["custom"] = {k: v for k, v in merged.items() if v is not None}
    if not sets:
        raise BadRequest("NOTHING_TO_UPDATE")
    req.tx.execute(f"UPDATE leads.students SET {', '.join(sets)} WHERE id = :s::uuid", **params)
    return next(s for s in _students(req, lead["id"]) if str(s["id"]) == sid)


handler = make_handler(router)
