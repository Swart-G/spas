"""Local SQLite journal for the isolated MVP. Only structured fixture facts are stored."""

import fcntl
import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict

from core.incidents.demo import DESCRIPTION, REPAIR, ROOT_CAUSES, RUNBOOK, SERVICE, STOPPED, TITLE
from core.incidents.models import Incident, IncidentStatus
from shared.contracts.knowledge import DiagnosticKnowledgeEvidence, VerifiedIncidentSource
from shared.contracts.messages import AgentMessage, StageEnum
from shared.time import utc_now

SCHEMA = (
    """CREATE TABLE incidents (
        id TEXT PRIMARY KEY, updated_at TEXT NOT NULL, status TEXT NOT NULL,
        cause TEXT, verified INTEGER NOT NULL, inflight TEXT, snapshot TEXT NOT NULL
    )""",
    "CREATE INDEX incident_similarity ON incidents(cause, verified, status, updated_at DESC)",
    """CREATE TABLE events (
        seq INTEGER PRIMARY KEY, incident_id TEXT NOT NULL REFERENCES incidents(id),
        at TEXT NOT NULL, kind TEXT NOT NULL, stage TEXT, attempt INTEGER NOT NULL,
        message_id TEXT, status TEXT NOT NULL, reason TEXT
    )""",
    "CREATE INDEX incident_events ON events(incident_id, seq)",
    """CREATE TABLE notes (
        id TEXT PRIMARY KEY, incident_id TEXT NOT NULL REFERENCES incidents(id),
        at TEXT NOT NULL, observation TEXT NOT NULL
    )""",
    "CREATE INDEX incident_notes ON notes(incident_id, at)",
    """CREATE TABLE executions (
        incident_id TEXT NOT NULL, attempt INTEGER NOT NULL, request_id TEXT NOT NULL UNIQUE,
        started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL, safety_checked INTEGER,
        PRIMARY KEY (incident_id, attempt)
    )""",
)

EVENT_REASONS = frozenset(
    {
        "fixture_not_started",
        "execution_unconfirmed",
        "interrupted_remediation",
        "interrupted_read",
        "operator_reviewed_running",
        "operator_reviewed_stopped",
        "awaiting_reconciliation",
        "stage_failed",
    }
)
RECEIPT_STATES = frozenset(
    {
        "succeeded",
        "failed",
        "denied",
        "approval_required",
        "timeout",
        "error",
        "unknown",
        "not_started",
        "timed_out",
    }
)


class NoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observation: Literal[
        "confirmed_outage", "confirmed_recovery", "follow_up_needed", "false_alarm"
    ]


class Note(NoteInput):
    id: UUID
    incident_id: UUID
    at: str


class JournalEvent(BaseModel):
    seq: int
    incident_id: UUID
    at: str
    kind: str
    stage: StageEnum | None
    attempt: int
    message_id: UUID | None
    status: IncidentStatus
    reason: str | None


def identifier(value):
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def facts(source):
    result = {}
    if not isinstance(source, Mapping):
        return result
    for key, values in (
        ("state", {"running", "stopped"}),
        ("availability", {"available", "unavailable"}),
    ):
        value = source.get(key)
        if isinstance(value, str) and value in values:
            result[key] = value
    if type(source.get("healthy")) is bool:
        result["healthy"] = source["healthy"]
    if source.get("service") == SERVICE:
        result["service"] = SERVICE
    return result


def receipts(values):
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return []
    output = []
    for receipt in values[:2]:
        if not isinstance(receipt, Mapping):
            continue
        status = receipt.get("status")
        value = {
            "status": status if isinstance(status, str) and status in RECEIPT_STATES else "unknown"
        }
        argv = receipt.get("argv")
        if isinstance(argv, (tuple, list)) and tuple(argv) == REPAIR:
            value["argv"] = list(REPAIR)
        if type(receipt.get("exit_code")) is int and -255 <= receipt["exit_code"] <= 255:
            value["exit_code"] = receipt["exit_code"]
        if type(receipt.get("safety_checked")) is bool:
            value["safety_checked"] = receipt["safety_checked"]
        if request_id := identifier(receipt.get("request_id")):
            value["request_id"] = request_id
        output.append(value)
    return output


def plan_data(plan):
    if not isinstance(plan, Mapping) or plan.get("runbook") != RUNBOOK:
        return {}
    actions = plan.get("actions")
    fixed = isinstance(actions, (tuple, list)) and list(actions) in ([list(REPAIR)], [REPAIR])
    return {"runbook": RUNBOOK, "actions": [list(REPAIR)] if fixed else []}


def verification_data(data):
    if type(data.get("resolved")) is not bool:
        return {}
    resolved = data["resolved"]
    return {
        "resolved": resolved,
        "details": "Service available" if resolved else "Service remains unavailable",
        "metrics": facts(data.get("metrics", {})),
    }


def safe_snapshot(incident):
    """Project onto an allowlist instead of storing free text or arbitrary payloads."""
    data = incident.model_dump(mode="json")
    data.update(
        title=TITLE,
        description=DESCRIPTION,
        metrics_log=facts(data["metrics_log"]),
        remediation_plan=plan_data(data["remediation_plan"]),
        execution_results=receipts(data["execution_results"]),
        verification=verification_data(data["verification"]),
    )
    if data["root_cause"] not in ROOT_CAUSES.values():
        data["root_cause"] = None
    if data["action_taken"] not in (
        "Simulated repair executed", "No change required", "Maintenance hold preserved"
    ):
        data["action_taken"] = None
    if data["last_error"] not in EVENT_REASONS:
        data["last_error"] = "stage_failed" if data["last_error"] else None
    for item in data["history"]:
        raw = item["output_data"]
        stage = item["stage"]
        if stage == StageEnum.VERIFICATION:
            output = verification_data(raw)
        elif stage == StageEnum.REMEDIATION:
            output = {
                "plan": plan_data(raw.get("plan")),
                "execution_results": receipts(raw.get("execution_results")),
            }
        else:
            output = {"metrics": facts(raw.get("metrics", raw))}
            if raw.get("root_cause") in ROOT_CAUSES.values():
                output["root_cause"] = raw["root_cause"]
            if stage == StageEnum.DIAGNOSIS and raw.get("knowledge_evidence") is not None:
                evidence = DiagnosticKnowledgeEvidence.model_validate(raw["knowledge_evidence"])
                output["knowledge_evidence"] = evidence.model_dump(mode="json")
        item["output_data"] = output
        item["error_message"] = "stage_failed" if item["error_message"] else None
    return data


class Journal:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for sql in SCHEMA:
                    db.execute(sql)
                db.execute("PRAGMA user_version = 1")
            elif version != 1:
                raise ValueError(f"Unsupported SPAS journal schema {version}")

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    @contextmanager
    def transaction(self):
        with self.connection() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def owner(self):
        with self.path.with_suffix(self.path.suffix + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another SPAS Orchestrator owns this journal") from exc
            yield

    def restore(self):
        with self.connection() as db:
            rows = db.execute("SELECT snapshot, inflight FROM incidents").fetchall()
        entries = {}
        for row in rows:
            incident = Incident.model_validate_json(row["snapshot"])
            inflight = row["inflight"]
            if inflight == StageEnum.REMEDIATION:
                incident.update_status(IncidentStatus.FAILED)
                incident.next_stage = None
                incident.reconciliation_required = True
                incident.last_error = "interrupted_remediation"
                self.save(
                    incident, "interrupted", stage=StageEnum.REMEDIATION, reason=incident.last_error
                )
            elif inflight:
                # The snapshot is taken before dispatch, so read-only stages can resume.
                self.save(
                    incident, "interrupted", stage=StageEnum(inflight), reason="interrupted_read"
                )
            entries[incident.incident_id] = incident
        return entries

    def save(self, incident, kind, *, message: AgentMessage | None = None, stage=None, reason=None):
        stage = message.stage if message else stage
        data = safe_snapshot(incident)
        incident_id = str(incident.incident_id)
        verified = (
            incident.verification.get("resolved") is True
            and incident.action_taken == "Simulated repair executed"
            and any(
                item.get("status") == "succeeded" and item.get("safety_checked") is True
                for item in incident.execution_results
            )
        )
        with self.transaction() as db:
            db.execute(
                """INSERT INTO incidents VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at,
                status=excluded.status, cause=excluded.cause, verified=excluded.verified,
                inflight=excluded.inflight, snapshot=excluded.snapshot""",
                (
                    incident_id,
                    incident.updated_at.isoformat(),
                    incident.status.value,
                    data["root_cause"],
                    verified,
                    stage if kind == "dispatch" else None,
                    json.dumps(data, ensure_ascii=False),
                ),
            )
            attempt = (
                message.payload.get("attempt", incident.attempt) if message else incident.attempt
            )
            db.execute(
                """INSERT INTO events
                (incident_id, at, kind, stage, attempt, message_id, status, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    incident_id,
                    utc_now().isoformat(),
                    kind,
                    stage,
                    attempt,
                    str(message.message_id) if message else None,
                    incident.status.value,
                    reason,
                ),
            )

    def list(self, limit, offset):
        with self.connection() as db:
            rows = db.execute(
                "SELECT snapshot FROM incidents ORDER BY updated_at DESC, id LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [Incident.model_validate_json(row["snapshot"]) for row in rows]

    def similar(self, cause, *, exclude=None, limit=3):
        if cause != STOPPED:
            return []
        with self.connection() as db:
            rows = db.execute(
                """SELECT id FROM incidents WHERE cause = ? AND verified = 1
                AND status = 'resolved' AND id != ? ORDER BY updated_at DESC, id LIMIT ?""",
                (cause, str(exclude or ""), limit),
            ).fetchall()
        return [VerifiedIncidentSource(incident_id=row["id"]) for row in rows]

    def events(self, incident_id, limit=100):
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE incident_id = ? ORDER BY seq DESC LIMIT ?",
                (str(incident_id), limit),
            ).fetchall()
        return [JournalEvent.model_validate(dict(row)) for row in reversed(rows)]

    def notes(self, incident_id):
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM notes WHERE incident_id = ? ORDER BY at DESC LIMIT 100",
                (str(incident_id),),
            ).fetchall()
        return [Note.model_validate(dict(row)) for row in rows]

    def add_note(self, incident_id, value, note_id):
        note_id = note_id or uuid4()
        with self.transaction() as db:
            exists = db.execute("SELECT 1 FROM notes WHERE id = ?", (str(note_id),)).fetchone()
            if (
                not exists
                and db.execute(
                    "SELECT COUNT(*) FROM notes WHERE incident_id = ?", (str(incident_id),)
                ).fetchone()[0]
                >= 100
            ):
                raise ValueError("Note capacity reached")
            db.execute(
                "INSERT OR IGNORE INTO notes VALUES (?, ?, ?, ?)",
                (str(note_id), str(incident_id), utc_now().isoformat(), value),
            )
            row = db.execute("SELECT * FROM notes WHERE id = ?", (str(note_id),)).fetchone()
        if row["incident_id"] != str(incident_id) or row["observation"] != value:
            raise ValueError("Note key already refers to different content")
        return Note.model_validate(dict(row))

    def find_notes(self, observation, limit):
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM notes WHERE observation = ? ORDER BY at DESC LIMIT ?",
                (observation, limit),
            ).fetchall()
        return [Note.model_validate(dict(row)) for row in rows]

    def execution_audit(self, incident_id):
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM executions WHERE incident_id = ? ORDER BY attempt",
                (str(incident_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    def metrics(self):
        with self.connection() as db:
            states = db.execute("SELECT status, COUNT(*) AS n FROM incidents GROUP BY status")
            incidents = {row["status"]: row["n"] for row in states}
            retry = db.execute("SELECT COUNT(*) FROM events WHERE kind = 'replan'").fetchone()[0]
            repairs = db.execute("SELECT COUNT(*) FROM incidents WHERE verified = 1").fetchone()[0]
            durations = db.execute("""SELECT
                (julianday(finished.at) - julianday(started.at)) * 86400
                FROM events started JOIN events finished
                ON started.message_id = finished.message_id
                WHERE started.kind = 'dispatch'
                AND finished.kind IN ('finished', 'replan')""").fetchall()
        return {
            "incidents": incidents,
            "replans": retry,
            "verified_repairs": repairs,
            "recorded_stage_count": len(durations),
            "recorded_stage_seconds": round(sum(max(0, item[0]) for item in durations), 3),
        }

    def reserve(self, incident_id, attempt, request_id):
        incident_id = identifier(incident_id)
        if incident_id is None:
            return False
        with self.transaction() as db:
            if attempt == 2:
                first = db.execute(
                    """SELECT status, safety_checked FROM executions
                    WHERE incident_id=? AND attempt=1""",
                    (incident_id,),
                ).fetchone()
                if first is None or first["status"] != "not_started" or not first["safety_checked"]:
                    return False
            if db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] >= 20000:
                return False
            return (
                db.execute(
                    """INSERT OR IGNORE INTO executions
                (incident_id, attempt, request_id, started_at, status)
                VALUES (?, ?, ?, ?, 'unknown')""",
                    (incident_id, attempt, identifier(request_id), utc_now().isoformat()),
                ).rowcount
                == 1
            )

    def finish(self, incident_id, attempt, request_id, result):
        with self.transaction() as db:
            updated = db.execute(
                """UPDATE executions SET finished_at=?, status=?, safety_checked=?
                WHERE incident_id=? AND attempt=? AND request_id=? AND finished_at IS NULL""",
                (
                    utc_now().isoformat(),
                    result.status,
                    result.safety_checked,
                    identifier(incident_id),
                    attempt,
                    identifier(request_id),
                ),
            ).rowcount
            if updated != 1:
                raise RuntimeError("Execution receipt has no durable reservation")
