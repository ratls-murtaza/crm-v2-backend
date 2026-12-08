"""Outbox relay: platform.outbox -> EventBridge (design doc section 8, platform.outbox).

Runs every minute on a schedule, and is also invoked right after any API request that
wrote outbox rows, so events usually go out within a second. Rows are claimed with
FOR UPDATE SKIP LOCKED, so two relays running at once never send the same row.
"""

import json
import os

from crm_shared.db import default_db
from crm_shared.log import log

BUS = os.environ.get("EVENT_BUS_NAME", "default")
SOURCE = "ratls.crm"
BATCH = 50
MAX_ATTEMPTS = 10


def relay_once(db, events_client):
    sent = failed = 0
    with db.transaction() as tx:
        rows = tx.query(
            "SELECT id, tenant_id, topic, payload, attempts, created_at FROM platform.outbox"
            " WHERE status = 'pending' AND available_at <= now()"
            " ORDER BY available_at LIMIT :n FOR UPDATE SKIP LOCKED", n=BATCH)
        for i in range(0, len(rows), 10):  # PutEvents takes up to 10 entries
            chunk = rows[i:i + 10]
            entries = [{
                "Source": SOURCE, "DetailType": r["topic"], "EventBusName": BUS,
                "Detail": json.dumps({"event_id": str(r["id"]), "tenant_id": str(r["tenant_id"]) if r["tenant_id"] else None,
                                      "occurred_at": str(r["created_at"]), **(r["payload"] or {})}, default=str),
            } for r in chunk]
            try:
                result = events_client.put_events(Entries=entries)
                outcomes = result.get("Entries", [])
            except Exception as exc:
                log("outbox_put_failed", error=str(exc), level="ERROR")
                outcomes = [{"ErrorCode": "Exception", "ErrorMessage": str(exc)}] * len(chunk)
            for r, outcome in zip(chunk, outcomes):
                if outcome.get("EventId"):
                    tx.execute("UPDATE platform.outbox SET status = 'sent', sent_at = now(), attempts = attempts + 1"
                               " WHERE id = :id::uuid", id=r["id"])
                    sent += 1
                else:
                    attempts = r["attempts"] + 1
                    tx.execute(
                        "UPDATE platform.outbox SET attempts = :a, last_error = :e,"
                        " status = CASE WHEN :a >= :max THEN 'failed' ELSE 'pending' END,"
                        " available_at = now() + make_interval(secs => least(power(2, :a), 900))"
                        " WHERE id = :id::uuid",
                        a=attempts, e=outcome.get("ErrorMessage", "unknown"), max=MAX_ATTEMPTS, id=r["id"])
                    failed += 1
    return sent, failed, len(rows)


def handler(event=None, context=None, db=None, events_client=None):
    db = db or default_db()
    if events_client is None:
        import boto3
        events_client = boto3.client("events")
    total_sent = total_failed = 0
    for _ in range(10):  # drain up to 500 rows per run
        sent, failed, seen = relay_once(db, events_client)
        total_sent += sent
        total_failed += failed
        if seen < BATCH:
            break
    if total_sent or total_failed:
        log("outbox_relayed", sent=total_sent, failed=total_failed)
    return {"sent": total_sent, "failed": total_failed}
