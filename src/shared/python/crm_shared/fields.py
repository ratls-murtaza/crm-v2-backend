"""Check client-specific fields (leads.custom, students.custom) against the compiled
ui field list (/fields/<key>). Unknown keys and wrong types are rejected on save.

Field definition example (ui /fields/grade):
    {"type": "select", "label": "Grade", "options_from": "grade", "required": true,
     "entity": "lead"}            # entity: lead (default) | student
"""

import datetime as _dt
import re

from .errors import ValidationFailed

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TYPES = {"text", "textarea", "number", "date", "datetime", "select", "multiselect",
         "boolean", "phone", "email"}


def custom_definitions(ui_config, entity, core_fields):
    fields = (ui_config or {}).get("fields") or {}
    return {k: v for k, v in fields.items()
            if isinstance(v, dict) and (v.get("entity") or "lead") == entity and k not in core_fields}


def _check_value(key, d, v, options):
    t = d.get("type", "text")
    if t in ("text", "textarea", "phone"):
        if not isinstance(v, str):
            return "must be text"
        if len(v) > int(d.get("max_length", 2000)):
            return "is too long"
    elif t == "email":
        if not isinstance(v, str) or not _EMAIL.match(v):
            return "must be an email address"
    elif t == "number":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return "must be a number"
    elif t == "boolean":
        if not isinstance(v, bool):
            return "must be true or false"
    elif t in ("date", "datetime"):
        try:
            (_dt.date if t == "date" else _dt.datetime).fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            return f"must be an ISO {t}"
    elif t == "select":
        if not isinstance(v, str):
            return "must be one option"
        if options is not None and v not in options:
            return "is not one of the options"
    elif t == "multiselect":
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            return "must be a list of options"
        if options is not None and any(x not in options for x in v):
            return "has a value that is not one of the options"
    return None


def validate_custom(custom, definitions, options_for, creating):
    """custom: dict sent by the client. options_for(list_key) -> set of allowed values.
    Returns the cleaned dict (None values remove a key on update)."""
    if custom is None:
        custom = {}
    if not isinstance(custom, dict):
        raise ValidationFailed("INVALID_CUSTOM", "custom must be an object")
    errors = {}
    for key, value in custom.items():
        d = definitions.get(key)
        if d is None:
            errors[key] = "is not a field for this client"
            continue
        if value is None:
            if d.get("required"):
                errors[key] = "is required"
            continue
        options = None
        if d.get("type") in ("select", "multiselect"):
            if d.get("options_from"):
                options = options_for(d["options_from"])
            elif isinstance(d.get("options"), list):
                options = {o["value"] if isinstance(o, dict) else o for o in d["options"]}
        problem = _check_value(key, d, value, options)
        if problem:
            errors[key] = problem
    if creating:
        for key, d in definitions.items():
            if d.get("required") and custom.get(key) in (None, "", []):
                errors.setdefault(key, "is required")
    if errors:
        raise ValidationFailed("INVALID_FIELDS", "Some fields are not valid", details=errors)
    return custom
