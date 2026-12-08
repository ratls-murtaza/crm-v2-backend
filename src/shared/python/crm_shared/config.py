"""Tenant configuration: compiling layers and reading the result (design doc sections 6-9).

A client's two documents, `ui` and `server`, are built by applying config.entries from
its layers in order:  base -> extends (profile, groups) -> tenant -> env.
Each entry targets a path (/fields/grade) with an op: merge, replace, append, remove, delete.
"""

import copy
import hashlib
import json
import re

from .errors import NotFound

DOCS = ("ui", "server")


# -- compiling ---------------------------------------------------------------------------
def split_path(path):
    if not path.startswith("/") or path == "/":
        raise ValueError(f"bad config path: {path!r}")
    return [p.replace("~1", "/").replace("~0", "~") for p in path[1:].split("/")]


def deep_merge(base, patch):
    if not isinstance(base, dict) or not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(base)
    for k, v in patch.items():
        out[k] = deep_merge(out.get(k), v) if k in out else copy.deepcopy(v)
    return out


def apply_entry(doc, path, op, value):
    parts = split_path(path)
    parent = doc
    for p in parts[:-1]:
        nxt = parent.get(p)
        if not isinstance(nxt, dict):
            if op == "delete":
                return doc
            nxt = parent[p] = {}
        parent = nxt
    key = parts[-1]
    current = parent.get(key)
    if op == "merge":
        parent[key] = deep_merge(current, value) if isinstance(current, dict) else copy.deepcopy(value)
    elif op == "replace":
        parent[key] = copy.deepcopy(value)
    elif op == "append":
        items = value if isinstance(value, list) else [value]
        parent[key] = (list(current) if isinstance(current, list) else []) + copy.deepcopy(items)
    elif op == "remove":
        drop = value if isinstance(value, list) else [value]
        if isinstance(current, list):
            parent[key] = [x for x in current if x not in drop]
    elif op == "delete":
        parent.pop(key, None)
    else:
        raise ValueError(f"unknown op {op!r}")
    return doc


def layer_order(tenant_code, extends, env):
    """['base:base', 'profile:coaching', 'group:bcg', 'tenant:KWC', 'env:prod']"""
    return ["base:base", *extends, f"tenant:{tenant_code}", f"env:{env}"]


_TERM = re.compile(r"\{\{terms\.([a-z0-9_]+)\}\}")


def _fill_terms(node, terms):
    if isinstance(node, str):
        return _TERM.sub(lambda m: str(terms.get(m.group(1), m.group(1).replace("_", " ").title())), node)
    if isinstance(node, list):
        return [_fill_terms(x, terms) for x in node]
    if isinstance(node, dict):
        return {k: _fill_terms(v, terms) for k, v in node.items()}
    return node


def compile_docs(entries, order):
    """entries: rows with layer ('kind:key'), doc, path, op, value. Returns {'ui':..,'server':..}."""
    rank = {layer: i for i, layer in enumerate(order)}
    docs = {d: {} for d in DOCS}
    for e in sorted((e for e in entries if e["layer"] in rank),
                    key=lambda e: (rank[e["layer"]], e["path"].count("/"), e["path"])):
        apply_entry(docs[e["doc"]], e["path"], e["op"], e.get("value"))
    # One /stages entry feeds both documents.
    for a, b in (("ui", "server"), ("server", "ui")):
        if "stages" in docs[a] and "stages" not in docs[b]:
            docs[b]["stages"] = copy.deepcopy(docs[a]["stages"])
    docs["ui"] = _fill_terms(docs["ui"], docs["ui"].get("terms") or {})
    return docs


def config_hash(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# -- reading (API side) ------------------------------------------------------------------
_compiled_cache = {}  # (tenant_id, doc) -> (version, hash, config)


def get_compiled(tx, tenant_id, doc, required=False):
    head = tx.one(
        "SELECT version, config_hash FROM config.compiled WHERE tenant_id = :t::uuid AND doc = :d"
        " ORDER BY version DESC LIMIT 1", t=tenant_id, d=doc)
    if not head:
        if required:
            raise NotFound("CONFIG_NOT_COMPILED")
        return {}
    hit = _compiled_cache.get((tenant_id, doc))
    if hit and hit[0] == head["version"]:
        return hit[2]
    row = tx.one(
        "SELECT config FROM config.compiled WHERE tenant_id = :t::uuid AND doc = :d AND version = :v",
        t=tenant_id, d=doc, v=head["version"])
    cfg = row["config"] if row else {}
    _compiled_cache[(tenant_id, doc)] = (head["version"], head["config_hash"], cfg)
    return cfg


def get_compiled_head(tx, tenant_id, doc):
    return tx.one(
        "SELECT version, config_hash FROM config.compiled WHERE tenant_id = :t::uuid AND doc = :d"
        " ORDER BY version DESC LIMIT 1", t=tenant_id, d=doc)


def list_values(tx, tenant_id, list_key, branch_id=None):
    """Active values of a config.lists key; a branch row overrides the all-branches row."""
    rows = tx.query(
        "SELECT DISTINCT ON (value) value, label, data FROM config.lists"
        " WHERE tenant_id = :t::uuid AND list_key = :k AND active"
        "   AND (branch_id IS NULL OR branch_id = :b::uuid)"
        " ORDER BY value, branch_id NULLS LAST",
        t=tenant_id, k=list_key, b=branch_id)
    return rows



def setting(tx, tenant_id, key, branch_id=None, default=None):
    row = tx.one(
        "SELECT value FROM config.settings WHERE tenant_id = :t::uuid AND key = :k"
        "   AND (branch_id IS NULL OR branch_id = :b::uuid)"
        " ORDER BY branch_id NULLS LAST LIMIT 1",
        t=tenant_id, k=key, b=branch_id)
    return row["value"] if row else default

