"""Platform operations that run as the migrator (table owner), not as app_runtime:
syncing the action catalogue, releasing base config, compiling client config and
creating a new client. Used by the migrator Lambda and by tests.
"""

from .actions import CATALOGUE, ROLE_TEMPLATES
from .config import DOCS, compile_docs, config_hash, layer_order


def sync_actions(tx):
    """identity.actions = actions.py. Removed actions cascade out of roles and grants."""
    keys = list(CATALOGUE)
    for a in CATALOGUE.values():
        tx.execute(
            "INSERT INTO identity.actions (key, feature_key, risky, portal, description)"
            " VALUES (:k, :f, :r, :p, :d)"
            " ON CONFLICT (key) DO UPDATE SET feature_key = EXCLUDED.feature_key,"
            "   risky = EXCLUDED.risky, portal = EXCLUDED.portal, description = EXCLUDED.description",
            k=a.key, f=a.feature, r=a.risky, p=a.portal, d=a.description)
    removed = tx.execute(
        "DELETE FROM identity.actions WHERE NOT (key = ANY(ARRAY(SELECT jsonb_array_elements_text(:k::jsonb))))",
        k=keys)
    # New or changed actions change what admins hold: invalidate every cache.
    tx.execute("UPDATE tenancy.tenants SET permissions_version = permissions_version + 1")
    return {"actions": len(keys), "removed": removed}


def ensure_layer(tx, kind, key, tenant_id=None, extends=None):
    row = tx.one("SELECT id FROM config.layers WHERE kind = :k AND key = :key", k=kind, key=key)
    if row:
        if extends is not None:
            tx.execute("UPDATE config.layers SET extends = ARRAY(SELECT jsonb_array_elements_text(:e::jsonb))"
                       " WHERE id = :id::uuid", e=extends, id=row["id"])
        return row["id"]
    return tx.one(
        "INSERT INTO config.layers (kind, key, tenant_id, extends)"
        " VALUES (:k, :key, :t::uuid, ARRAY(SELECT jsonb_array_elements_text(:e::jsonb))) RETURNING id",
        k=kind, key=key, t=tenant_id, e=extends or [])["id"]


def release_layer_entries(tx, kind, key, entries, title):
    """Write a layer's entries (from code) as one config.changes row of kind 'release'."""
    layer_id = ensure_layer(tx, kind, key)
    items = []
    for e in entries:
        old = tx.one("SELECT op, value FROM config.entries WHERE layer_id = :l::uuid AND doc = :d AND path = :p",
                     l=layer_id, d=e["doc"], p=e["path"])
        if old and old["op"] == e.get("op", "merge") and old["value"] == e["value"]:
            continue
        items.append({"layer": f"{kind}:{key}", **e, "old_value": old["value"] if old else None})
        tx.execute(
            "INSERT INTO config.entries (layer_id, doc, path, op, value)"
            " VALUES (:l::uuid, :d, :p, :o, :v::jsonb)"
            " ON CONFLICT (layer_id, doc, path) DO UPDATE SET op = EXCLUDED.op, value = EXCLUDED.value,"
            "   version = config.entries.version + 1, updated_at = now()",
            l=layer_id, d=e["doc"], p=e["path"], o=e.get("op", "merge"), v=e["value"])
    if not items:
        return None
    return tx.one(
        "INSERT INTO config.changes (kind, title, status, items, applied_at)"
        " VALUES ('release', :t, 'applied', :i::jsonb, now()) RETURNING id",
        t=title, i=items)["id"]


def compile_tenant(tx, tenant_id, env, change_id=None):
    """Recompile a client's ui and server docs; writes a new version only when changed."""
    layer = tx.one("SELECT l.key, l.extends FROM config.layers l WHERE l.kind = 'tenant' AND l.tenant_id = :t::uuid",
                   t=tenant_id)
    if not layer:
        raise ValueError(f"tenant {tenant_id} has no config layer")
    order = layer_order(layer["key"], layer["extends"] or [], env)
    entries = tx.query(
        "SELECT l.kind || ':' || l.key AS layer, e.doc, e.path, e.op, e.value"
        " FROM config.entries e JOIN config.layers l ON l.id = e.layer_id"
        " WHERE (l.kind || ':' || l.key) = ANY(ARRAY(SELECT jsonb_array_elements_text(:o::jsonb)))",
        o=order)
    docs = compile_docs(entries, order)
    written = {}
    for doc in DOCS:
        h = config_hash(docs[doc])
        head = tx.one("SELECT version, config_hash FROM config.compiled WHERE tenant_id = :t::uuid AND doc = :d"
                      " ORDER BY version DESC LIMIT 1", t=tenant_id, d=doc)
        if head and head["config_hash"] == h:
            continue
        version = (head["version"] + 1) if head else 1
        tx.execute(
            "INSERT INTO config.compiled (tenant_id, doc, version, config, config_hash, change_id)"
            " VALUES (:t::uuid, :d, :v, :c::jsonb, :h, :ch::uuid)",
            t=tenant_id, d=doc, v=version, c=docs[doc], h=h, ch=change_id)
        written[doc] = version
    return written


def compile_all(tx, env, change_id=None):
    out = {}
    for t in tx.query("SELECT tenant_id FROM config.layers WHERE kind = 'tenant'"):
        out[str(t["tenant_id"])] = compile_tenant(tx, t["tenant_id"], env, change_id)
    return out


def create_roles(tx, tenant_id):
    """Copy the role templates into a new client."""
    roles = {}
    for key, t in ROLE_TEMPLATES.items():
        role_id = tx.one(
            "INSERT INTO identity.roles (tenant_id, key, label, is_admin, is_portal, from_template)"
            " VALUES (:t::uuid, :k, :l, :a, :p, :k) RETURNING id",
            t=tenant_id, k=key, l=t["label"], a=t.get("is_admin", False), p=t.get("is_portal", False))["id"]
        for action in t["actions"]:
            tx.execute(
                "INSERT INTO identity.role_actions (role_id, tenant_id, action_key, scope)"
                " VALUES (:r::uuid, :t::uuid, :a, :s::identity.access_scope)",
                r=role_id, t=tenant_id, a=action, s=t["scope"])
        roles[key] = role_id
    return roles


def create_tenant(tx, code, name, institution_type, plan_key, branches, admin, env,
                  groups=(), subdomain=None, enforcement_mode="log_only"):
    """New client: tenant, subscription, roles, branches, first admin, config layer, compile.

    branches: [{"code": "AND", "name": "Andheri"}]
    admin:    {"name", "email", "phone"?, "firebase_uid"}
    """
    tenant_id = tx.one(
        "INSERT INTO tenancy.tenants (code, name, subdomain, institution_type, enforcement_mode)"
        " VALUES (:c, :n, :s, :i, :m) RETURNING id",
        c=code, n=name, s=subdomain, i=institution_type, m=enforcement_mode)["id"]
    tx.query("SELECT set_config('app.tenant_id', :t, true)", t=str(tenant_id))
    plan = tx.one("SELECT id FROM billing.plans WHERE key = :k", k=plan_key)
    if not plan:
        raise ValueError(f"unknown plan {plan_key}")
    tx.execute("INSERT INTO billing.subscriptions (tenant_id, plan_id) VALUES (:t::uuid, :p::uuid)",
               t=tenant_id, p=plan["id"])
    roles = create_roles(tx, tenant_id)
    branch_ids = {}
    for b in branches:
        branch_ids[b["code"]] = tx.one(
            "INSERT INTO tenancy.branches (tenant_id, code, name) VALUES (:t::uuid, :c, :n) RETURNING id",
            t=tenant_id, c=b["code"], n=b["name"])["id"]
    admin_id = tx.one(
        "INSERT INTO identity.users (tenant_id, firebase_uid, name, email, phone)"
        " VALUES (:t::uuid, :f, :n, :e, :p) RETURNING id",
        t=tenant_id, f=admin.get("firebase_uid"), n=admin["name"], e=admin.get("email"), p=admin.get("phone"))["id"]
    tx.execute("INSERT INTO identity.memberships (tenant_id, user_id, role_id) VALUES (:t::uuid, :u::uuid, :r::uuid)",
               t=tenant_id, u=admin_id, r=roles["admin"])
    extends = [f"profile:{institution_type}"] + [f"group:{g}" for g in groups]
    layer_id = ensure_layer(tx, "tenant", code, tenant_id=tenant_id, extends=extends)
    ensure_layer(tx, "profile", institution_type)
    for g in groups:
        ensure_layer(tx, "group", g)
    ensure_layer(tx, "env", env)
    compiled = compile_tenant(tx, tenant_id, env)
    return {"tenant_id": tenant_id, "roles": roles, "branches": branch_ids, "admin_user_id": admin_id,
            "layer_id": layer_id, "compiled": compiled}
