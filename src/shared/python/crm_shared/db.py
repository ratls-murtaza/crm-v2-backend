"""Aurora PostgreSQL access through the RDS Data API (HTTPS, no VPC, no connection pool).

Every request runs in one transaction. The first statement sets the session values that
Row-Level Security reads (app.tenant_id, app.user_id, app.lead_id), transaction-local, so
nothing leaks between requests.

    with db.transaction(tenant_id=t, user_id=u) as tx:
        rows = tx.query("SELECT ... WHERE stage = :stage", stage=2)

Parameters are passed as named :params. Cast in SQL (:id::uuid, :at::timestamptz,
:data::jsonb) - the Data API sends most values as strings. Lists and dicts are sent as
JSON text; use them with ::jsonb, or with uuid_list()/text_list() below for ANY(...).
"""

import datetime as _dt
import decimal
import json
import os
import re
import uuid
from contextlib import contextmanager

from .errors import BadRequest, Conflict, NotFound

# Columns that hold jsonb. The Data API returns json values as strings; these get parsed.
JSON_COLUMNS = {
    "custom", "data", "payload", "config", "value", "items", "limits", "settings",
    "access", "perms", "old_row", "new_row", "stats", "filter", "steps", "variables",
}

# Postgres arrays we read in code. If the Data API hands one back as a '{a,b}' literal
# instead of a JSON array, it is parsed here.
ARRAY_COLUMNS = {"tags", "allowed_ips", "extends", "member_user_ids", "groups", "branches"}

_SQLSTATE = re.compile(r"SQLState:\s*([0-9A-Z]{5})")


def uuid_list(name):
    """SQL for `= ANY(...)` against a list parameter sent as JSON text."""
    return f"ARRAY(SELECT jsonb_array_elements_text(:{name}::jsonb))::uuid[]"


def text_list(name):
    return f"ARRAY(SELECT jsonb_array_elements_text(:{name}::jsonb))"


def _param(name, value):
    if value is None:
        field = {"isNull": True}
    elif isinstance(value, bool):
        field = {"booleanValue": value}
    elif isinstance(value, int):
        field = {"longValue": value}
    elif isinstance(value, float):
        field = {"doubleValue": value}
    elif isinstance(value, decimal.Decimal):
        field = {"stringValue": str(value)}
    elif isinstance(value, (_dt.datetime, _dt.date)):
        field = {"stringValue": value.isoformat()}
    elif isinstance(value, uuid.UUID):
        field = {"stringValue": str(value)}
    elif isinstance(value, (dict, list, tuple)):
        field = {"stringValue": json.dumps(value, default=str)}
    else:
        field = {"stringValue": str(value)}
    return {"name": name, "value": field}


def parse_pg_array(text):
    """'{a,"b c",NULL}' -> ['a', 'b c', None] (one-dimensional text arrays)."""
    inner = text.strip()[1:-1]
    out, buf, quoted, i, was_quoted = [], [], False, 0, False
    while i < len(inner):
        c = inner[i]
        if quoted:
            if c == "\\" and i + 1 < len(inner):
                buf.append(inner[i + 1])
                i += 1
            elif c == '"':
                quoted = False
            else:
                buf.append(c)
        elif c == '"':
            quoted = was_quoted = True
        elif c == ",":
            item = "".join(buf)
            out.append(None if (item == "NULL" and not was_quoted) else item)
            buf, was_quoted = [], False
        else:
            buf.append(c)
        i += 1
    if inner:
        item = "".join(buf)
        out.append(None if (item == "NULL" and not was_quoted) else item)
    return out


def _decode_row(row):
    for k, v in row.items():
        if k in ARRAY_COLUMNS and isinstance(v, str) and v.startswith("{") and v.endswith("}"):
            row[k] = parse_pg_array(v)
            continue
        if k in JSON_COLUMNS and isinstance(v, str):
            try:
                row[k] = json.loads(v)
            except ValueError:
                pass
    return row


def map_db_error(exc):
    """Turn a Postgres error coming back through the Data API into an ApiError."""
    msg = str(exc)
    m = _SQLSTATE.search(msg)
    state = m.group(1) if m else None
    if state == "P0001":  # RAISE EXCEPTION 'CODE' from our triggers
        code = re.search(r"ERROR:\s*(?:P0001:\s*)?([A-Z_]+)", msg)
        return Conflict(code.group(1) if code else "RULE_VIOLATION")
    if state == "23505":
        constraint = re.search(r'constraint "([^"]+)"', msg)
        return Conflict("DUPLICATE", details={"constraint": constraint.group(1) if constraint else None})
    if state == "23503":
        return BadRequest("INVALID_REFERENCE")
    if state in ("23514", "23502"):
        return BadRequest("CONSTRAINT_FAILED")
    if state in ("22P02", "22007", "22008", "22003"):
        return BadRequest("INVALID_VALUE")
    if state == "42501":
        return NotFound()  # RLS WITH CHECK failure: the row isn't yours
    return None


class Tx:
    def __init__(self, db, tx_id):
        self._db = db
        self.id = tx_id

    def _run(self, sql, params):
        try:
            res = self._db.client.execute_statement(
                resourceArn=self._db.cluster_arn,
                secretArn=self._db.secret_arn,
                database=self._db.database,
                sql=sql,
                parameters=[_param(k, v) for k, v in params.items()],
                transactionId=self.id,
                formatRecordsAs="JSON",
            )
        except Exception as exc:  # botocore errors carry the Postgres message
            mapped = map_db_error(exc)
            if mapped:
                raise mapped from exc
            raise
        return res

    def query(self, sql, **params):
        res = self._run(sql, params)
        records = res.get("formattedRecords")
        if not records:
            return []
        return [_decode_row(r) for r in json.loads(records)]

    def one(self, sql, **params):
        rows = self.query(sql, **params)
        return rows[0] if rows else None

    def value(self, sql, **params):
        row = self.one(sql, **params)
        return next(iter(row.values())) if row else None

    def execute(self, sql, **params):
        res = self._run(sql, params)
        return res.get("numberOfRecordsUpdated", 0)


class Db:
    def __init__(self, client=None, cluster_arn=None, secret_arn=None, database=None):
        self._client = client
        self.cluster_arn = cluster_arn or os.environ.get("DB_CLUSTER_ARN", "")
        self.secret_arn = secret_arn or os.environ.get("DB_SECRET_ARN", "")
        self.database = database or os.environ.get("DB_NAME", "crm")

    @property
    def client(self):
        if self._client is None:
            import boto3  # available in the Lambda runtime
            self._client = boto3.client("rds-data")
        return self._client

    @contextmanager
    def transaction(self, tenant_id=None, user_id=None, lead_id=None, firebase_uid=None):
        tx_id = self.client.begin_transaction(
            resourceArn=self.cluster_arn, secretArn=self.secret_arn, database=self.database
        )["transactionId"]
        tx = Tx(self, tx_id)
        try:
            tx.query(
                # Distinct aliases: the Data API rejects results with duplicate column names.
                "SELECT set_config('app.tenant_id', :t, true) AS tenant_id, set_config('app.user_id', :u, true) AS user_id,"
                " set_config('app.lead_id', :l, true) AS lead_id, set_config('app.firebase_uid', :f, true) AS firebase_uid",
                t=str(tenant_id or ""), u=str(user_id or ""), l=str(lead_id or ""), f=firebase_uid or "",
            )
            yield tx
        except BaseException:
            try:
                self.client.rollback_transaction(
                    resourceArn=self.cluster_arn, secretArn=self.secret_arn, transactionId=tx_id
                )
            except Exception:  # the transaction may already be gone; the original error matters
                pass
            raise
        else:
            try:
                self.client.commit_transaction(
                    resourceArn=self.cluster_arn, secretArn=self.secret_arn, transactionId=tx_id
                )
            except Exception as exc:  # deferred constraints (e.g. NO_ADMIN_LEFT) fire at commit
                mapped = map_db_error(exc)
                if mapped:
                    raise mapped from exc
                raise


_default = None


def default_db():
    global _default
    if _default is None:
        _default = Db()
    return _default


def set_default_db(db):
    """Tests swap in a Db backed by a local Postgres."""
    global _default
    _default = db


__all__ = ["Db", "Tx", "default_db", "set_default_db", "uuid_list", "text_list"]
