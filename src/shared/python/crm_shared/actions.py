"""Action catalogue and role templates.

Actions are named <feature>.<verb>. This file is the source of truth: the migrator syncs
it into identity.actions on every deploy, so code and database always agree.
"""

from collections import namedtuple

Action = namedtuple("Action", "key feature risky portal description")


def _a(key, risky=False, description=""):
    feature = "portal" if key.startswith("portal.") else key.split(".", 1)[0]
    if feature in ("permissions", "users", "branches", "settings", "billing"):
        feature = "core"
    return Action(key, feature, risky, key.startswith("portal."), description)


# Features in "core" are always on, whatever the plan.
CORE_FEATURES = frozenset({"core"})

CATALOGUE = {a.key: a for a in [
    # Leads (enquiries)
    _a("leads.view", description="See enquiries"),
    _a("leads.create", description="Add enquiries"),
    _a("leads.edit", description="Edit enquiries, add notes, change stage"),
    _a("leads.delete", risky=True, description="Archive enquiries"),
    _a("leads.reassign", risky=True, description="Change an enquiry's owner"),
    _a("leads.export", risky=True, description="Export enquiries"),
    _a("leads.bulk_modify", risky=True, description="Change many enquiries at once"),
    _a("leads.view_phone", risky=True, description="See full phone numbers"),
    _a("leads.view_email", risky=True, description="See full email addresses"),
    # Tasks (calls, follow-ups, appointments, virtual meetings)
    _a("tasks.view", description="See tasks and appointments"),
    _a("tasks.create", description="Create tasks and book appointments"),
    _a("tasks.edit", description="Reschedule or cancel tasks"),
    _a("tasks.complete", description="Complete tasks with an outcome"),
    _a("tasks.distribute", risky=True, description="Reassign tasks to other staff"),
    # Campaigns and reports (later milestones; declared now so roles can hold them)
    _a("campaigns.view"),
    _a("campaigns.send", risky=True),
    _a("reports.view"),
    # Core administration
    _a("users.view"),
    _a("users.manage", description="Add, deactivate and edit staff"),
    _a("permissions.manage", risky=True, description="Edit roles, grants and teams"),
    _a("branches.manage"),
    _a("settings.manage", description="Edit settings and option lists"),
    _a("billing.manage", risky=True),
    # Portal (parents and students, scope self)
    _a("portal.profile.view"),
    _a("portal.profile.edit"),
    _a("portal.documents.upload"),
    _a("portal.application.submit"),
    _a("portal.appointments.view"),
    _a("portal.appointments.book"),
    _a("portal.messages.view"),
]}


# Role templates copied into each new client (design doc section 3). Clients' admins
# edit their copies; later template changes reach existing clients only via a migration.
ROLE_TEMPLATES = {
    "admin": {"label": "Admin", "is_admin": True, "scope": "all", "actions": []},
    "branch_head": {
        "label": "Branch head", "scope": "branch",
        "actions": [
            "leads.view", "leads.create", "leads.edit", "leads.delete", "leads.reassign",
            "leads.export", "leads.bulk_modify", "leads.view_phone", "leads.view_email",
            "tasks.view", "tasks.create", "tasks.edit", "tasks.complete", "tasks.distribute",
            "campaigns.view", "campaigns.send", "reports.view",
            "users.view", "users.manage", "permissions.manage",
        ],
    },
    "supervisor": {
        "label": "Supervisor", "scope": "team",
        "actions": ["leads.view", "leads.edit", "leads.reassign", "tasks.view", "tasks.distribute"],
    },
    "counsellor": {
        "label": "Counsellor", "scope": "own",
        "actions": ["leads.view", "leads.create", "leads.edit",
                    "tasks.view", "tasks.create", "tasks.edit", "tasks.complete"],
    },
    "telecaller": {
        "label": "Telecaller", "scope": "own",
        "actions": ["leads.view", "leads.create", "leads.view_phone", "tasks.view", "tasks.complete"],
    },
    "parent": {
        "label": "Parent", "is_portal": True, "scope": "self",
        "actions": ["portal.profile.view", "portal.profile.edit", "portal.documents.upload",
                    "portal.application.submit", "portal.appointments.view",
                    "portal.appointments.book", "portal.messages.view"],
    },
    "student": {
        "label": "Student", "is_portal": True, "scope": "self",
        "actions": ["portal.profile.view", "portal.documents.upload"],
    },
}

# Sanity check at import: templates only use known actions.
for _key, _t in ROLE_TEMPLATES.items():
    for _act in _t["actions"]:
        assert _act in CATALOGUE, f"role template {_key} uses unknown action {_act}"
