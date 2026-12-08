from helpers import make_tenant, add_user, owner_db
from crm_shared.db import Db
from fake_rds import FakeRdsData


def test_resolve_access_counsellor():
    t = make_tenant()
    u = add_user(t, "counsellor", "AND")
    d = Db(client=FakeRdsData(), cluster_arn="a", secret_arn="s", database="crm")
    with d.transaction(tenant_id=t["tenant_id"], user_id=u) as tx:
        perms = tx.one("SELECT identity.resolve_access(:u::uuid) AS access", u=u)["access"]
    print(perms)
    assert perms["allow"]["leads.edit"] == {t["branches"]["AND"]: "own"}
    assert "leads" in perms["features"]
    assert perms["branches"] == [t["branches"]["AND"]]
