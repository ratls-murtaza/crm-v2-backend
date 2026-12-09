"""A stand-in for boto3's `rds-data` client that runs SQL on a local Postgres through psql.

It mimics what the code relies on: named :params, transactions, formatRecordsAs=JSON
(jsonb values come back as JSON strings), numberOfRecordsUpdated, and errors whose text
ends in `SQLState: XXXXX`. Tests run as app_runtime, so Row-Level Security is real.
"""

import itertools
import json
import os
import re
import subprocess
import uuid

PG = dict(host=os.environ.get("PGHOST", "/tmp"), port=os.environ.get("PGPORT", "5433"),
          db=os.environ.get("TEST_DB", "crm"))
_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")
_ERROR = re.compile(r"^ERROR:\s+(?:([0-9A-Z]{5}):\s+)?(.*)$")
_TAG = re.compile(r"^(INSERT \d+|UPDATE|DELETE|INSERT) ?(\d+)?$")
_END = "__END_OF_STATEMENT__"


class DataApiError(Exception):
    pass


class UnsupportedResultException(Exception):
    pass


def _no_duplicates(pairs):
    """The real Data API refuses JSON results with duplicate column names."""
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise UnsupportedResultException(
            "The result can't be converted to JSON because it has a duplicate column.")
    return dict(pairs)


def _literal(field):
    if field.get("isNull"):
        return "NULL"
    if "booleanValue" in field:
        return "TRUE" if field["booleanValue"] else "FALSE"
    if "longValue" in field:
        return str(int(field["longValue"]))
    if "doubleValue" in field:
        return repr(float(field["doubleValue"]))
    return "'" + str(field["stringValue"]).replace("'", "''") + "'"


def render(sql, parameters):
    values = {p["name"]: _literal(p["value"]) for p in parameters or []}

    def sub(m):
        if m.group(1) not in values:
            raise DataApiError(f"missing parameter {m.group(1)}")
        return values[m.group(1)]
    return _PARAM.sub(sub, sql)


def _returns_rows(sql):
    s = sql.lstrip().upper()
    return s.startswith("SELECT") or s.startswith("WITH") or " RETURNING " in f" {s.replace(chr(10), ' ')} "


class _Session:
    def __init__(self, user):
        self.proc = subprocess.Popen(
            ["psql", "-h", PG["host"], "-p", PG["port"], "-U", user, "-d", PG["db"],
             "-X", "-A", "-t", "-v", "ON_ERROR_STOP=0", "-v", "VERBOSITY=verbose", "-P", "pager=off"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
        )

    def run(self, sql):
        self.proc.stdin.write(sql.rstrip().rstrip(";") + ";\n\\echo " + _END + "\n")
        self.proc.stdin.flush()
        lines = []
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            if line == _END:
                break
            lines.append(line)
        errors = [i for i, l in enumerate(lines) if l.startswith("ERROR:")]
        if errors:
            m = _ERROR.match(lines[errors[0]])
            state, msg = (m.group(1), m.group(2)) if m else ("XX000", lines[errors[0]])
            raise DataApiError(f"ERROR: {msg}; SQLState: {state}")
        return lines

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


class FakeRdsData:
    def __init__(self, user="app_runtime"):
        self.user = user
        self.sessions = {}
        self.statements = 0
        self._ids = itertools.count(1)

    def begin_transaction(self, **_):
        tx = f"tx-{next(self._ids)}-{uuid.uuid4().hex[:6]}"
        s = _Session(self.user)
        s.run("BEGIN")
        self.sessions[tx] = s
        return {"transactionId": tx}

    def commit_transaction(self, transactionId, **_):
        s = self.sessions.pop(transactionId)
        try:
            s.run("COMMIT")
        finally:
            s.close()
        return {"transactionStatus": "Transaction Committed"}

    def rollback_transaction(self, transactionId, **_):
        s = self.sessions.pop(transactionId, None)
        if s:
            try:
                s.run("ROLLBACK")
            finally:
                s.close()
        return {"transactionStatus": "Rollback Complete"}

    def execute_statement(self, sql, parameters=None, transactionId=None, formatRecordsAs=None, **_):
        self.statements += 1
        own = transactionId is None
        s = _Session(self.user) if own else self.sessions[transactionId]
        try:
            text = render(sql, parameters)
            if _returns_rows(text):
                lines = s.run(f"WITH __r AS ({text}) SELECT coalesce(json_agg(__r), '[]') FROM __r")
                rows = json.loads("\n".join(l for l in lines if l.strip()) or "[]", object_pairs_hook=_no_duplicates)
                for r in rows:  # the Data API returns json/jsonb values as strings
                    for k, v in r.items():
                        if isinstance(v, dict):
                            r[k] = json.dumps(v)
                return {"formattedRecords": json.dumps(rows), "numberOfRecordsUpdated": 0}
            lines = s.run(text)
            count = 0
            for l in lines:
                parts = l.split()
                if parts and parts[0] in ("UPDATE", "DELETE", "INSERT") and parts[-1].isdigit():
                    count = int(parts[-1])
            return {"numberOfRecordsUpdated": count}
        finally:
            if own:
                s.close()
