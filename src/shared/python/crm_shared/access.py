"""Access decisions on top of identity.resolve_access() (design doc sections 1-2).

    feature in plan?        -> else FEATURE_NOT_IN_PLAN
    no deny, >= 1 allow?    -> else PERMISSION_DENIED   (deny wins; checked at the record's branch)
    record within scope?    -> else NOT_FOUND           (own / team / branch / all; portal = self)

These are pure functions over the `perms` dict so they can be unit-tested without a
database. The request pipeline (http.py) decides whether a failure is enforced or only
logged (log_only mode).
"""

from .actions import CATALOGUE, CORE_FEATURES

SCOPE_ORDER = {"self": 0, "own": 1, "team": 2, "branch": 3, "all": 4}
ALL = "*"


class Denied(Exception):
    def __init__(self, code, status=403):
        self.code = code
        self.status = status
        super().__init__(code)


def _feature_ok(perms, action):
    meta = CATALOGUE.get(action)
    if meta is None:
        raise Denied("UNKNOWN_ACTION", status=400)
    if meta.feature in CORE_FEATURES:
        return
    if meta.feature not in (perms.get("features") or []):
        raise Denied("FEATURE_NOT_IN_PLAN")


def _denied_at(perms, action, branch):
    denies = (perms.get("deny") or {}).get(action) or []
    return ALL in denies or (branch is not None and branch in denies)


def staff_scope(perms, action, branch=None):
    """Widest scope the user has for `action` at `branch` (None = at any branch).

    Raises Denied when the feature is off, a deny applies, or nothing allows it.
    """
    _feature_ok(perms, action)
    if CATALOGUE[action].portal:
        raise Denied("PERMISSION_DENIED")
    branch = str(branch) if branch is not None else None
    if _denied_at(perms, action, branch):
        raise Denied("PERMISSION_DENIED")
    allows = (perms.get("allow") or {}).get(action) or {}
    denies = set((perms.get("deny") or {}).get(action) or [])
    if branch is None:
        scopes = [s for b, s in allows.items() if s and b not in denies]
    else:
        scopes = [s for b, s in allows.items() if s and b in (branch, ALL)]
    if not scopes:
        raise Denied("PERMISSION_DENIED")
    return max(scopes, key=SCOPE_ORDER.get)


def record_in_scope(perms, scope, user_id, branch, owner_id):
    """Is a record owned by `owner_id` at `branch` inside `scope` for this user?"""
    if scope in ("all", "branch"):
        return True
    user_id, owner_id = str(user_id), (str(owner_id) if owner_id else None)
    if scope == "own":
        return owner_id == user_id
    if scope == "team":
        team = set((perms.get("teams") or {}).get(str(branch)) or [])
        return owner_id is not None and (owner_id == user_id or owner_id in team)
    return False


def staff_can(perms, action, branch=None):
    try:
        staff_scope(perms, action, branch)
        return True
    except Denied:
        return False


def portal_check(perms, action, lead_id):
    """Portal actions: feature on, held by the user's portal role on this enquiry, no deny."""
    _feature_ok(perms, action)
    if not CATALOGUE[action].portal:
        raise Denied("PERMISSION_DENIED")
    if _denied_at(perms, action, None):
        raise Denied("PERMISSION_DENIED")
    for m in perms.get("portal") or []:
        if str(m.get("lead_id")) == str(lead_id) and action in (m.get("actions") or []):
            return "self"
    raise Denied("PERMISSION_DENIED")


def list_filter(perms, action, user_id, branch_col="branch_id", owner_col="owner_user_id", prefix="acl"):
    """SQL WHERE fragment limiting a list to what the user may see for `action`.

    Returns (sql, params). Raises Denied if the user can't do `action` anywhere.
    Per branch the widest scope wins; explicitly denied branches are excluded.
    """
    _feature_ok(perms, action)
    denies = set((perms.get("deny") or {}).get(action) or [])
    if ALL in denies:
        raise Denied("PERMISSION_DENIED")
    allows = {b: s for b, s in ((perms.get("allow") or {}).get(action) or {}).items() if s}
    wildcard = allows.pop(ALL, None)
    specific = {b: s for b, s in allows.items() if b not in denies}
    if wildcard:  # a tenant-wide allow lifts weaker branch-specific scopes
        specific = {b: max(s, wildcard, key=SCOPE_ORDER.get) for b, s in specific.items()}
    if not specific and not wildcard:
        raise Denied("PERMISSION_DENIED")

    params = {f"{prefix}_me": str(user_id)}
    teams = perms.get("teams") or {}
    clauses = []
    n = 0

    def scope_sql(scope, branch):
        nonlocal n
        if scope in ("all", "branch"):
            return "TRUE"
        if scope == "own":
            return f"{owner_col} = :{prefix}_me::uuid"
        if scope == "team":
            members = sorted(set(teams.get(branch) or []) | {str(user_id)}) if branch else [str(user_id)]
            n += 1
            key = f"{prefix}_team{n}"
            params[key] = members
            return f"{owner_col} = ANY(ARRAY(SELECT jsonb_array_elements_text(:{key}::jsonb))::uuid[])"
        return "FALSE"

    for branch, scope in sorted(specific.items()):
        n += 1
        key = f"{prefix}_b{n}"
        params[key] = branch
        clauses.append(f"({branch_col} = :{key}::uuid AND {scope_sql(scope, branch)})")

    if wildcard:
        excluded = sorted(set(specific) | (denies - {ALL}))
        key = f"{prefix}_excl"
        params[key] = excluded
        not_excluded = f"NOT ({branch_col} = ANY(ARRAY(SELECT jsonb_array_elements_text(:{key}::jsonb))::uuid[]))"
        if wildcard == "team":
            # team members are per branch: one clause per branch with a team, plus own records
            team_clauses = [f"{owner_col} = :{prefix}_me::uuid"]
            for branch in sorted(teams):
                if branch in excluded:
                    continue
                n += 1
                bkey = f"{prefix}_tb{n}"
                params[bkey] = branch
                team_clauses.append(f"({branch_col} = :{bkey}::uuid AND {scope_sql('team', branch)})")
            clauses.append(f"({not_excluded} AND ({' OR '.join(team_clauses)}))")
        else:
            clauses.append(f"({not_excluded} AND {scope_sql(wildcard, None)})")

    return "(" + " OR ".join(clauses) + ")", params


def mask_phone(phone):
    if not phone:
        return phone
    keep = 4
    head = phone[:3] if phone.startswith("+") else ""
    return head + "*" * max(len(phone) - len(head) - keep, 0) + phone[-keep:]


def mask_email(email):
    if not email or "@" not in email:
        return email
    name, domain = email.split("@", 1)
    return (name[:1] + "***@" + domain) if name else "***@" + domain
