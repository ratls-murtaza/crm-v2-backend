"""Structured JSON logs (one line per event) for CloudWatch Logs Insights."""

import json
import sys
import time


def log(event, level="INFO", **fields):
    line = {"ts": round(time.time(), 3), "level": level, "event": event, **fields}
    sys.stdout.write(json.dumps(line, default=str) + "\n")
