import os
import subprocess
import sys
import uuid

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ("src/shared/python", "src/migrator", "src/leads", "src/tasks", "src/authorizer", "src/workers", "src/core", "src/portal", "tests"):
    sys.path.insert(0, os.path.join(ROOT, sub))

from fake_rds import FakeRdsData  # noqa: E402
from crm_shared import db as dbmod  # noqa: E402
from crm_shared.actions import CATALOGUE  # noqa: E402

PSQL = ["psql", "-h", os.environ.get("PGHOST", "/tmp"), "-p", os.environ.get("PGPORT", "5433"),
        "-U", "postgres", "-d", os.environ.get("TEST_DB", "crm"), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]


def admin_sql(sql):
    """Run SQL as the owner (bypasses RLS) - for fixtures only."""
    out = subprocess.run(PSQL + ["-c", sql], capture_output=True, text=True)
    if out.returncode:
        raise RuntimeError(out.stderr)
    return out.stdout.strip()


@pytest.fixture(scope="session", autouse=True)
def database():
    subprocess.run([os.path.join(ROOT, "scripts", "reset_local_db.sh")], check=True, capture_output=True)
    values = ",".join(
        f"('{a.key}','{a.feature}',{str(a.risky).lower()},{str(a.portal).lower()})" for a in CATALOGUE.values())
    admin_sql(f"INSERT INTO identity.actions (key, feature_key, risky, portal) VALUES {values}")
    yield


@pytest.fixture(autouse=True)
def db():
    d = dbmod.Db(client=FakeRdsData(), cluster_arn="arn:test", secret_arn="arn:test", database="crm")
    dbmod.set_default_db(d)
    return d


def new_id():
    return str(uuid.uuid4())
