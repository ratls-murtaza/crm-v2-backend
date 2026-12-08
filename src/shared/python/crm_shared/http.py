"""Request pipeline shared by every API Lambda (design doc section 2).

    1 Login       authorizer verified the Firebase token; here: user/client active, the
                  user has a membership for the side they called (staff or portal), the
                  X-Branch-Id is one of theirs, and the IP is in the branch's allow-list.
    2 Action      each route declares exactly one action; a handler that never checks it
                  fails loudly (ACCESS_NOT_CHECKED) so nothing ships unchecked.
    3-5 Plan, permission, scope   req.check() / req.list_filter(); in log_only mode the
                  failures are written to identity.access_log and the request continues.
    6 Masking     req.can() decides what the response shows; always enforced.

    router = Router()

    @router.route("GET /v1/leads/{id}", action="leads.view")
    def get_lead(req):
        lead = load(req.tx, req.path["id"])
        req.check("leads.view", branch=lead["branch_id"], owner=lead["owner_user_id"])
        return lead

    handler = make_handler(router)
"""

import base64
import ipaddress
import json
import os
import time
import uuid

from . import access
from .access import Denied
from .actions import CATALOGUE
from .db import default_db
from .errors import ApiError, BadRequest, Forbidden, NotFound, Unauthorized
from .log import log

PERMS_TTL_SECONDS = int(os.environ.get("PERMS_TTL_SECONDS", "120"))  # doc: 60-300 s
_perms_cache = {}  # user_id -> (loaded_at, perms)


class Router:
    def __init__(self):
        self.routes = {}

    def route(self, route_key, action):
        """action=None only for login-level routes such as GET /v1/me."""
        if action is not None and action not in CATALOGUE:
            raise ValueError(f"{route_key}: unknown action {action}")

        def deco(fn):
            self.routes[route_key] = (fn, action)
            return fn
        return deco


def _json_default(o):
    if isinstance(o, uuid.UUID):
        return str(o)
    return str(o)


def response(status, body=None, headers=None):
    out = {
        "statusCode": status,
        "headers": {"content-type": "application/json", **(headers or {})},
    }
    if body is not None:
        out["body"] = json.dumps(body, default=_json_default)
    return out


class Request:
    def __init__(self, event, tx, auth, perms, mode, branch_id, lead_id, route_action):
        self.event = event
        self.tx = tx
        self.user_id = auth["user_id"]
        self.tenant_id = auth["tenant_id"]
        self.perms = perms
        self.mode = mode                      # 'staff' | 'portal'
        self.branch_id = branch_id            # X-Branch-Id (staff); None = all branches
        self.lead_id = lead_id                # portal: the enquiry this request is about
        self.route_action = route_action
        self.enforce = perms.get("enforcement_mode") == "enforce"
        self.path = event.get("pathParameters") or {}
        self.query = event.get("queryStringParameters") or {}
        self.request_id = (event.get("requestContext") or {}).get("requestId")
        self.checked = False
        self.outbox_written = False
        self._body = None

    # -- input -------------------------------------------------------------------------
    @property
    def body(self):
        if self._body is None:
            raw = self.event.get("body") or ""
            if self.event.get("isBase64Encoded"):
                raw = base64.b64decode(raw).decode()
            try:
                self._body = json.loads(raw) if raw else {}
            except ValueError:
                raise BadRequest("INVALID_JSON")
            if not isinstance(self._body, dict):
                raise BadRequest("INVALID_JSON", "Body must be a JSON object")
        return self._body

    # -- access ------------------------------------------------------------------------
    def _deny(self, code, action, branch=None, record_id=None, status=403):
        self.tx.execute(
            "INSERT INTO identity.access_log (tenant_id, kind, actor_user_id, action_key, data)"
            " VALUES (:t::uuid, 'denial', :u::uuid, :a, :d::jsonb)",
            t=self.tenant_id, u=self.user_id, a=action,
            d={"code": code, "branch_id": branch, "record_id": record_id,
               "enforced": self.enforce, "route": self.event.get("routeKey"), "mode": self.mode},
        )
        log("access_denied", code=code, action=action, enforced=self.enforce)
        if self.enforce:
            if status == 404:
                raise NotFound()
            raise ApiError(code, status=status)

    def check(self, action, branch=None, owner=None, record_id=None):
        """Plan, permission and (for one record) scope. Returns the scope, or None when a
        failure was only logged (log_only)."""
        self.checked = True
        try:
            if self.mode == "portal":
                return access.portal_check(self.perms, action, self.lead_id)
            scope = access.staff_scope(self.perms, action, branch)
        except Denied as d:
            if d.status == 400:
                raise BadRequest(d.code)
            self._deny(d.code, action, branch, record_id)
            return None
        if owner is not None or record_id is not None:
            if not access.record_in_scope(self.perms, scope, self.user_id, branch, owner):
                self._deny("OUT_OF_SCOPE", action, branch, record_id, status=404)
                return None
        return scope

    def list_filter(self, action, branch_col="branch_id", owner_col="owner_user_id"):
        """WHERE fragment for list endpoints. In log_only mode the filter is computed (so
        errors surface) but not applied, and only the branch picker narrows the list."""
        self.checked = True
        if self.mode == "portal":
            access.portal_check(self.perms, action, self.lead_id)
            return "TRUE", {}  # RLS (app.lead_id) already limits rows to the enquiry
        try:
            sql, params = access.list_filter(self.perms, action, self.user_id, branch_col, owner_col)
        except Denied as d:
            self._deny(d.code, action, self.branch_id)
            return ("FALSE", {}) if self.enforce else ("TRUE", {})
        if not self.enforce:
            return "TRUE", {}
        return sql, params

    def can(self, action, branch=None):
        """Quiet check for masking and UI hints (step 6). Always enforced."""
        if self.mode == "portal":
            try:
                access.portal_check(self.perms, action, self.lead_id)
                return True
            except Denied:
                return False
        return access.staff_can(self.perms, action, branch)

    def can_see(self, action, branch, owner):
        """Quiet record-level check (action at the record's branch + record scope)."""
        if self.mode == "portal":
            return self.can(action)
        try:
            scope = access.staff_scope(self.perms, action, branch)
        except Denied:
            return False
        return access.record_in_scope(self.perms, scope, self.user_id, branch, owner)

    # -- side effects ------------------------------------------------------------------
    def emit(self, topic, payload, available_at=None):
        """Transactional outbox: the event is stored with the change and relayed after."""
        self.tx.execute(
            "INSERT INTO platform.outbox (tenant_id, topic, payload, available_at)"
            " VALUES (:t::uuid, :topic, :p::jsonb, COALESCE(:at::timestamptz, now()))",
            t=self.tenant_id, topic=topic,
            p={**payload, "tenant_id": self.tenant_id, "actor_user_id": self.user_id},
            at=available_at,
        )
        self.outbox_written = True


# -- pipeline helpers ------------------------------------------------------------------
def _auth_context(event):
    ctx = ((event.get("requestContext") or {}).get("authorizer") or {}).get("lambda") or {}
    if not ctx.get("user_id") or not ctx.get("tenant_id"):
        raise Unauthorized()
    return ctx


def _headers(event):
    return {k.lower(): v for k, v in (event.get("headers") or {}).items()}


def _ip_allowed(ip, allowed):
    if not allowed:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in allowed:
        try:
            if addr in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def load_perms(tx, user_id):
    """resolve_access() result, cached per Lambda instance by permissions_version."""
    state = tx.one(
        "SELECT t.permissions_version AS version, t.status, u.active"
        " FROM identity.users u JOIN tenancy.tenants t ON t.id = u.tenant_id"
        " WHERE u.id = :u::uuid AND u.deleted_at IS NULL",
        u=user_id,
    )
    if not state or not state["active"] or state["status"] != "active":
        raise Unauthorized("ACCOUNT_INACTIVE")
    now = time.time()
    hit = _perms_cache.get(user_id)
    if hit:
        loaded_at, perms = hit
        valid_until = perms.get("_valid_until_ts")
        if (perms.get("version") == state["version"] and now - loaded_at < PERMS_TTL_SECONDS
                and (valid_until is None or now < valid_until)):
            return perms
    perms = tx.one("SELECT identity.resolve_access(:u::uuid) AS access", u=user_id)["access"]
    if perms is None:
        raise Unauthorized("ACCOUNT_INACTIVE")
    if perms.get("valid_until"):
        from datetime import datetime
        perms["_valid_until_ts"] = datetime.fromisoformat(
            str(perms["valid_until"]).replace("Z", "+00:00")).timestamp()
    _perms_cache[user_id] = (now, perms)
    return perms


def _resolve_mode(tx, event, perms):
    path = event.get("rawPath") or (event.get("routeKey") or " ").split(" ", 1)[1]
    headers = _headers(event)
    wants_portal = path == "/v1/me" and (event.get("queryStringParameters") or {}).get("mode") == "portal"
    if path.startswith("/v1/portal/") or wants_portal:
        portal = perms.get("portal") or []
        if not portal:
            raise Forbidden("NO_ACCESS_FOR_MODE")
        wanted = headers.get("x-lead-id")
        if wanted:
            if not any(str(m["lead_id"]) == wanted for m in portal):
                raise Forbidden("NO_ACCESS_FOR_MODE")
            return "portal", None, wanted
        return "portal", None, str(portal[0]["lead_id"])

    branches = perms.get("branches") or []
    if not branches:
        raise Forbidden("NO_ACCESS_FOR_MODE")
    branch = headers.get("x-branch-id") or None
    tenant_wide = access.ALL in branches
    if branch in (None, "all"):
        if tenant_wide:
            branch = None                      # "All branches" in the branch picker
        elif branch is None and len(branches) == 1:
            branch = branches[0]
        elif branch is None:
            raise BadRequest("BRANCH_REQUIRED", "Send X-Branch-Id (the branch picked at login)")
        else:
            raise Forbidden("NO_ACCESS_FOR_MODE")
    elif branch not in branches and not tenant_wide:
        raise Forbidden("NO_ACCESS_FOR_MODE")
    if branch:
        row = tx.one("SELECT allowed_ips FROM tenancy.branches WHERE id = :b::uuid AND active", b=branch)
        if not row:
            raise Forbidden("NO_ACCESS_FOR_MODE")
        ip = ((event.get("requestContext") or {}).get("http") or {}).get("sourceIp", "")
        if not _ip_allowed(ip, row.get("allowed_ips") or []):
            raise Forbidden("IP_NOT_ALLOWED")
    return "staff", branch, None


def _invoke_relay():
    fn = os.environ.get("OUTBOX_RELAY_FUNCTION")
    if not fn:
        return
    try:
        import boto3
        boto3.client("lambda").invoke(FunctionName=fn, InvocationType="Event", Payload=b"{}")
    except Exception as exc:  # the scheduled relay picks it up within a minute anyway
        log("relay_invoke_failed", error=str(exc))


def make_handler(router, db_factory=default_db):
    def handler(event, context=None):
        started = time.time()
        route_key = event.get("routeKey", "")
        try:
            if route_key not in router.routes:
                raise BadRequest("UNKNOWN_ACTION")
            fn, action = router.routes[route_key]
            auth = _auth_context(event)
            db = db_factory()
            with db.transaction(tenant_id=auth["tenant_id"], user_id=auth["user_id"]) as tx:
                perms = load_perms(tx, auth["user_id"])
                mode, branch_id, lead_id = _resolve_mode(tx, event, perms)
                if lead_id:
                    # Portal: from here on RLS shows only this enquiry's rows.
                    tx.query("SELECT set_config('app.lead_id', :l, true)", l=lead_id)
                req = Request(event, tx, auth, perms, mode, branch_id, lead_id, action)
                result = fn(req)
                if action is not None and not req.checked:
                    log("access_not_checked", route=route_key)
                    raise ApiError("ACCESS_NOT_CHECKED")
            if req.outbox_written:
                _invoke_relay()
            if not isinstance(result, tuple):
                result = (200, result)
            status, body, extra_headers = (result + (None,))[:3]
            log("request", route=route_key, status=status, ms=int((time.time() - started) * 1000))
            return response(status, body, extra_headers)
        except ApiError as err:
            log("request", route=route_key, status=err.status, code=err.code,
                ms=int((time.time() - started) * 1000))
            return response(err.status, err.body())
        except Exception as exc:
            log("unhandled_error", route=route_key, error=repr(exc), level="ERROR")
            return response(500, {"error": {"code": "INTERNAL_ERROR", "message": "Something went wrong"}})
    return handler
