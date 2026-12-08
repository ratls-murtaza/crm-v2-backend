"""The five access rules as pure functions (no database)."""

import pytest

from crm_shared import access
from crm_shared.access import Denied

A, B = "branch-a", "branch-b"
ME, OTHER, MATE = "u-me", "u-other", "u-mate"


def perms(allow=None, deny=None, features=("leads", "tasks", "portal"), teams=None, portal=None):
    return {"allow": allow or {}, "deny": deny or {}, "features": list(features), "teams": teams or {},
            "portal": portal or []}


def test_nothing_allowed_unless_granted():
    with pytest.raises(Denied) as e:
        access.staff_scope(perms(), "leads.view", A)
    assert e.value.code == "PERMISSION_DENIED"


def test_feature_not_in_plan():
    p = perms(allow={"leads.view": {"*": "all"}}, features=("tasks",))
    with pytest.raises(Denied) as e:
        access.staff_scope(p, "leads.view", A)
    assert e.value.code == "FEATURE_NOT_IN_PLAN"


def test_core_features_ignore_plan():
    p = perms(allow={"users.view": {"*": "all"}}, features=())
    assert access.staff_scope(p, "users.view", A) == "all"


def test_unknown_action_is_400():
    with pytest.raises(Denied) as e:
        access.staff_scope(perms(), "leads.fly", A)
    assert e.value.status == 400


def test_allows_add_up_widest_scope_wins():
    p = perms(allow={"leads.view": {A: "own", "*": "team"}})
    assert access.staff_scope(p, "leads.view", A) == "team"
    assert access.staff_scope(p, "leads.view", B) == "team"


def test_checked_at_record_branch():
    p = perms(allow={"leads.edit": {A: "branch"}})
    assert access.staff_scope(p, "leads.edit", A) == "branch"
    with pytest.raises(Denied):
        access.staff_scope(p, "leads.edit", B)


def test_deny_always_wins_even_admin():
    p = perms(allow={"leads.export": {"*": "all"}}, deny={"leads.export": ["*"]})
    with pytest.raises(Denied):
        access.staff_scope(p, "leads.export", A)
    p = perms(allow={"leads.export": {"*": "all"}}, deny={"leads.export": [B]})
    assert access.staff_scope(p, "leads.export", A) == "all"
    with pytest.raises(Denied):
        access.staff_scope(p, "leads.export", B)


def test_record_scopes():
    p = perms(teams={A: [ME, MATE]})
    assert access.record_in_scope(p, "own", ME, A, ME)
    assert not access.record_in_scope(p, "own", ME, A, OTHER)
    assert access.record_in_scope(p, "team", ME, A, MATE)
    assert not access.record_in_scope(p, "team", ME, A, OTHER)
    assert not access.record_in_scope(p, "team", ME, B, MATE)  # teams are per branch
    assert access.record_in_scope(p, "branch", ME, A, OTHER)
    assert not access.record_in_scope(p, "own", ME, A, None)


def test_portal_actions_only_on_linked_enquiry():
    p = perms(portal=[{"lead_id": "L1", "actions": ["portal.profile.view"]}])
    assert access.portal_check(p, "portal.profile.view", "L1") == "self"
    with pytest.raises(Denied):
        access.portal_check(p, "portal.profile.view", "L2")
    with pytest.raises(Denied):
        access.portal_check(p, "portal.profile.edit", "L1")
    with pytest.raises(Denied):  # staff actions are never portal actions
        access.portal_check(p, "leads.view", "L1")


def test_staff_scope_rejects_portal_actions():
    p = perms(allow={"portal.profile.view": {"*": "self"}})
    with pytest.raises(Denied):
        access.staff_scope(p, "portal.profile.view", A)


def test_list_filter_own_and_branch():
    p = perms(allow={"leads.view": {A: "own", B: "branch"}})
    sql, params = access.list_filter(p, "leads.view", ME)
    assert "owner_user_id = :acl_me::uuid" in sql
    assert A in params.values() and B in params.values()


def test_list_filter_wildcard_excludes_denied_branch():
    p = perms(allow={"leads.view": {"*": "all"}}, deny={"leads.view": [B]})
    sql, params = access.list_filter(p, "leads.view", ME)
    assert params["acl_excl"] == [B]


def test_list_filter_denied_everywhere():
    p = perms(allow={"leads.view": {"*": "all"}}, deny={"leads.view": ["*"]})
    with pytest.raises(Denied):
        access.list_filter(p, "leads.view", ME)


def test_masking():
    assert access.mask_phone("+919876543210") == "+91******3210"
    assert access.mask_email("parent@example.com") == "p***@example.com"
    assert access.mask_phone(None) is None
