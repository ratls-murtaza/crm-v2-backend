"""Session and configuration endpoints (login-level: no action beyond a valid membership).

GET /v1/me?mode=staff|portal      who am I, my branches, my permissions, config version
GET /v1/config/ui                 compiled ui document (ETag / If-None-Match -> 304)
GET /v1/config/lists/{list_key}   option list values (branch rows override all-branch rows)
"""

import re

from crm_shared.config import get_compiled, get_compiled_head, list_values
from crm_shared.errors import BadRequest
from crm_shared.http import Router, make_handler

router = Router()


@router.route("GET /v1/me", action=None)
def me(req):
    p = req.perms
    user = req.tx.one("SELECT id, name, email, phone FROM identity.users WHERE id = :u::uuid", u=req.user_id)
    tenant = req.tx.one("SELECT code, name, institution_type, timezone, enforcement_mode FROM tenancy.tenants"
                        " WHERE id = :t::uuid", t=req.tenant_id)
    head = get_compiled_head(req.tx, req.tenant_id, "ui")
    out = {"mode": req.mode, "user": user, "tenant": tenant,
           "ui_config": {"version": head["version"], "hash": head["config_hash"]} if head else None,
           "features": p.get("features", [])}
    if req.mode == "portal":
        out["enquiries"] = [{"lead_id": m["lead_id"], "student_id": m["student_id"], "role": m["role"],
                             "actions": m["actions"]} for m in p.get("portal", [])]
        out["lead_id"] = req.lead_id
        return out
    branches = req.tx.query("SELECT id, code, name FROM tenancy.branches WHERE active ORDER BY name")
    mine = set(p.get("branches", []))
    if "*" not in mine:
        branches = [b for b in branches if str(b["id"]) in mine]
    out.update(
        branches=branches,
        all_branches="*" in mine,
        admin=p.get("admin", False),
        # The UI uses these only to show or hide things; the API enforces.
        permissions={"allow": p.get("allow", {}), "deny": p.get("deny", {})},
        has_portal_access=bool(p.get("portal")),
    )
    if p.get("admin"):
        seats = req.tx.one(
            "SELECT (SELECT count(DISTINCT u.id) FROM identity.users u JOIN identity.memberships m ON m.user_id = u.id"
            "         JOIN identity.roles r ON r.id = m.role_id AND NOT r.is_portal"
            "         WHERE u.active AND u.deleted_at IS NULL) AS used,"
            "       (SELECT COALESCE((pl.limits->>'users')::int, 0) + s.extra_seats FROM billing.subscriptions s"
            "         JOIN billing.plans pl ON pl.id = s.plan_id"
            "         WHERE s.status IN ('trialing','active','past_due') ORDER BY s.created_at DESC LIMIT 1) AS seat_limit")
        out["seats"] = seats
    return out


@router.route("GET /v1/config/ui", action=None)
def ui_config(req):
    head = get_compiled_head(req.tx, req.tenant_id, "ui")
    if not head:
        return {"version": 0, "config": {}}
    etag = f'"{head["config_hash"]}"'
    headers = {k.lower(): v for k, v in (req.event.get("headers") or {}).items()}
    if headers.get("if-none-match") == etag:
        return 304, None, {"etag": etag}
    return 200, {"version": head["version"], "hash": head["config_hash"],
                 "config": get_compiled(req.tx, req.tenant_id, "ui")}, {"etag": etag}


@router.route("GET /v1/config/lists/{list_key}", action=None)
def list_config(req):
    key = req.path.get("list_key", "")
    if not re.match(r"^[a-z][a-z0-9_]{0,62}$", key):
        raise BadRequest("INVALID_LIST_KEY")
    rows = list_values(req.tx, req.tenant_id, key, req.branch_id)
    return {"list_key": key, "items": rows}


handler = make_handler(router)
