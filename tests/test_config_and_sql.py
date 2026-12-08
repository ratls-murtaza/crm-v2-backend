import os
import subprocess

from crm_shared.config import compile_docs, config_hash, layer_order
from sqlsplit import split_sql
import migrator
from crm_shared.db import Db
from fake_rds import FakeRdsData
from conftest import ROOT


def test_layer_order():
    assert layer_order("KWC", ["profile:coaching", "group:bcg"], "prod") == [
        "base:base", "profile:coaching", "group:bcg", "tenant:KWC", "env:prod"]


def test_compile_ops_and_terms():
    order = layer_order("KWC", ["profile:coaching"], "dev")
    entries = [
        {"layer": "base:base", "doc": "ui", "path": "/terms", "op": "merge", "value": {"grade": "Grade", "stage": "Stage"}},
        {"layer": "base:base", "doc": "ui", "path": "/fields/grade", "op": "merge",
         "value": {"type": "select", "label": "{{terms.grade}}"}},
        {"layer": "base:base", "doc": "ui", "path": "/menu", "op": "replace", "value": ["a", "b", "c"]},
        {"layer": "profile:coaching", "doc": "ui", "path": "/terms", "op": "merge", "value": {"grade": "Course"}},
        {"layer": "tenant:KWC", "doc": "ui", "path": "/menu", "op": "remove", "value": "b"},
        {"layer": "tenant:KWC", "doc": "ui", "path": "/menu", "op": "append", "value": ["d"]},
        {"layer": "tenant:KWC", "doc": "server", "path": "/logic/CALL SUCCESSFUL", "op": "merge", "value": {"stage_change": "+1"}},
        {"layer": "tenant:OTHER", "doc": "ui", "path": "/menu", "op": "replace", "value": ["zzz"]},
        {"layer": "env:dev", "doc": "server", "path": "/files/bucket", "op": "replace", "value": "dev-bucket"},
        {"layer": "base:base", "doc": "ui", "path": "/stages", "op": "replace", "value": [{"id": 0, "name": "New"}]},
    ]
    docs = compile_docs(entries, order)
    assert docs["ui"]["terms"] == {"grade": "Course", "stage": "Stage"}
    assert docs["ui"]["fields"]["grade"]["label"] == "Course"
    # remove and append both apply within the tenant layer, in path order
    assert sorted(docs["ui"]["menu"]) == ["a", "c", "d"]
    assert docs["server"]["logic"]["CALL SUCCESSFUL"] == {"stage_change": "+1"}
    assert docs["server"]["files"]["bucket"] == "dev-bucket"
    assert docs["server"]["stages"] == [{"id": 0, "name": "New"}]  # copied across
    assert config_hash(docs["ui"]) == config_hash(dict(docs["ui"]))


def test_split_sql_handles_functions_and_strings():
    text = """
    -- comment; with semicolon
    CREATE TABLE a (x text DEFAULT 'it''s; fine');
    CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $$ BEGIN RETURN 1; END $$;
    DO $body$ BEGIN PERFORM 1; END $body$;
    /* block; comment */ SELECT ";" AS "semi;colon"
    """
    stmts = split_sql(text)
    assert len(stmts) == 4
    assert "it''s; fine" in stmts[0]
    assert stmts[1].endswith("END $$")


def test_migrator_applies_all_migrations_on_a_fresh_database():
    """The real deploy path: migration files split and run through the Data API."""
    psql = ["psql", "-h", "/tmp", "-p", "5433", "-U", "postgres", "-X", "-q"]
    subprocess.run(psql + ["-c", "DROP DATABASE IF EXISTS crm_migtest", "-c", "CREATE DATABASE crm_migtest"],
                   check=True, capture_output=True)
    os.environ["TEST_DB"] = "crm_migtest"
    try:
        import fake_rds
        fake_rds.PG["db"] = "crm_migtest"
        db = Db(client=FakeRdsData(user="postgres"), cluster_arn="a", secret_arn="s", database="crm_migtest")
        migrator.ensure_app_role(db, "local")
        applied = migrator.apply_migrations(db)
        assert applied == sorted(os.listdir(os.path.join(ROOT, "src/migrator/migrations")))
        assert migrator.apply_migrations(db) == []  # idempotent
        out = migrator.release(db)
        assert out["actions"]["actions"] > 20
    finally:
        fake_rds.PG["db"] = "crm"
        os.environ["TEST_DB"] = "crm"


def test_pg_array_literal_parsing():
    from crm_shared.db import _decode_row
    row = _decode_row({"tags": '{vip,"two words",NULL}', "allowed_ips": "{}", "custom": '{"a": 1}', "name": "{x}"})
    assert row == {"tags": ["vip", "two words", None], "allowed_ips": [], "custom": {"a": 1}, "name": "{x}"}
