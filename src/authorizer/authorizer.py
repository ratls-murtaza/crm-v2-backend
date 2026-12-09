"""API Gateway (HTTP API) Lambda authorizer, simple responses.

1. Verify the Firebase ID token (Google public keys, cached).
2. Find identity.users by firebase_uid; the user and the client must be active.
   A Firebase account the CRM doesn't know gets nothing.

Membership-for-mode, X-Branch-Id and IP allow-list checks run in the request pipeline
(crm_shared.http), because API Gateway caches this answer per token.
"""

import os

from crm_shared.db import default_db
from crm_shared.firebase import InvalidToken, verify_id_token
from crm_shared.log import log

PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "")
# "false" only in dev, for test accounts with dummy emails (design doc: verified email required)
REQUIRE_VERIFIED_EMAIL = os.environ.get("REQUIRE_VERIFIED_EMAIL", "true").lower() != "false"
DENY = {"isAuthorized": False}


def _token(event):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    value = headers.get("authorization", "")
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return None


def handler(event, context=None, db=None, verify=verify_id_token):
    token = _token(event)
    if not token:
        return DENY
    try:
        claims = verify(token, PROJECT_ID, require_verified_email=REQUIRE_VERIFIED_EMAIL)
    except InvalidToken as exc:
        log("auth_rejected", reason=str(exc))
        return DENY
    uid = claims["sub"]
    db = db or default_db()
    with db.transaction(firebase_uid=uid) as tx:
        user = tx.one(
            "SELECT id, tenant_id, active, deleted_at FROM identity.users WHERE firebase_uid = :f", f=uid)
        if not user or not user["active"] or user["deleted_at"]:
            log("auth_rejected", reason="unknown_or_inactive_user")
            return DENY
        tx.query("SELECT set_config('app.tenant_id', :t, true)", t=str(user["tenant_id"]))
        tenant = tx.one("SELECT status FROM tenancy.tenants WHERE id = :t::uuid", t=user["tenant_id"])
        if not tenant or tenant["status"] != "active":
            log("auth_rejected", reason="client_inactive")
            return DENY
    return {
        "isAuthorized": True,
        "context": {"user_id": str(user["id"]), "tenant_id": str(user["tenant_id"]), "firebase_uid": uid},
    }
