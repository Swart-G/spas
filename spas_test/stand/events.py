"""One JSON event per line; timestamps for display, monotonic clocks for durations."""

import json
import logging
import os
import threading
import time
from datetime import UTC, datetime

_lock = threading.Lock()
_sequence = 0
PREFIX = "SPAS_EVENT "


def emit(event, **fields):
    global _sequence
    with _lock:
        _sequence += 1
        record = {
            "schema_version": 1,
            "timestamp": datetime.now(UTC).isoformat(timespec="microseconds"),
            "monotonic_ns": time.monotonic_ns(),
            "run_id": os.environ.get("SPAS_RUN_ID", "local-test"),
            "case": os.environ.get("SPAS_CASE", "recovery"),
            "component": os.environ.get("SPAS_COMPONENT", "harness"),
            "pid": os.getpid(),
            "sequence": _sequence,
            "event": event,
            **fields,
        }
        print(PREFIX + json.dumps(record, ensure_ascii=False, allow_nan=False), flush=True)
    return record


class AuditBridge(logging.Handler):
    """Keep upstream audit intact and export its safe fields into the timeline."""

    def emit(self, record):
        from executer.server_mcp.Logging import FIELDS, REQUEST_CONTEXT

        if record.name.startswith("executor"):
            context = REQUEST_CONTEXT.get() or {}
            fields = {
                key: getattr(record, key, context.get(key))
                for key in FIELDS
                if getattr(record, key, context.get(key)) is not None
            }
            fields.pop("pid", None)
            emit("audit." + record.getMessage(), **fields)


def install_audit_bridge():
    logging.getLogger("executor").addHandler(AuditBridge())
