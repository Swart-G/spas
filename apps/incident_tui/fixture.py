"""Offline demo of known API shapes, with a fixed clock and no network."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from .model import incident_detail

FIXED_NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
ROLES = {
    "triage": "triage_agent",
    "diagnosis": "diagnostic_agent",
    "remediation": "remediation_agent",
    "verification": "diagnostic_agent",
}


def fixture_id(number):
    return str(UUID(int=number << 96))


def case(number, status, plan, *, attempt=1, review=False, upcoming=None):
    incident_id = fixture_id(number)
    snapshot = {
        "incident_id": incident_id,
        "title": "Demo service unavailable",
        "status": status,
        "next_stage": upcoming,
        "attempt": attempt,
        "reconciliation_required": review,
        "updated_at": FIXED_NOW.isoformat(),
        "history": [],
        "knowledge_refs": [],
    }
    events, executor = [], []
    start = FIXED_NOW - timedelta(seconds=42)

    def at(offset):
        return (start + timedelta(seconds=offset)).isoformat()

    def event(kind, seconds, stage=None, turn=1, message=None, *, phase="new", reason=None):
        events.append(
            {
                "seq": len(events) + 1,
                "incident_id": incident_id,
                "kind": kind,
                "stage": stage,
                "attempt": turn,
                "message_id": message,
                "at": at(seconds),
                "status": phase,
                "reason": reason,
            }
        )

    event("created", 0)
    for index, (stage, turn, outcome) in enumerate(plan, start=1):
        message = fixture_id(number * 100 + index)
        seconds = index * 5
        event("dispatch", seconds, stage, turn, message)
        if stage == "remediation":
            executor.append(
                {
                    "incident_id": incident_id,
                    "attempt": turn,
                    "request_id": fixture_id(number * 100 + index + 10),
                    "started_at": at(seconds + 1),
                    "finished_at": at(seconds + 2) if outcome else None,
                    "status": outcome,
                    "safety_checked": int(bool(outcome)),
                }
            )
        if outcome is None:
            continue
        evidence = {}
        if stage == "diagnosis" and number == 1:
            evidence = {
                "cause": "ordinary_stop",
                "incidents": {
                    "operation": "search_verified_incidents",
                    "source_ids": [fixture_id(6)],
                    "conflicting_source_ids": [],
                },
                "instructions": {
                    "operation": "search_allowed_instructions",
                    "source_ids": ["demo-service-v1"],
                },
            }
        reason = "execution_unconfirmed" if outcome == "unknown" else None
        if reason:
            snapshot["last_error"] = reason
        kind = "finished"
        phase = (
            {
                "triage": "investigating",
                "diagnosis": "remediating",
                "remediation": "verifying",
                "verification": "resolved",
            }[stage]
            if outcome == "succeeded"
            else "failed"
        )
        if outcome == "not_started":
            kind, reason, phase = "replan", "fixture_not_started", "investigating"
        output = {"knowledge_evidence": evidence} if evidence else {}
        if stage == "verification":
            output["resolved"] = outcome == "succeeded"
        snapshot["history"].append(
            {
                "incident_id": incident_id,
                "message_id": message,
                "stage": stage,
                "sender": ROLES[stage],
                "receiver": "orchestrator",
                "timestamp": at(seconds + 3),
                "is_success": outcome == "succeeded",
                "output_data": output,
            }
        )
        event(
            kind,
            seconds + 3,
            stage,
            turn,
            message,
            phase=phase,
            reason=reason,
        )

    return incident_detail(snapshot, {"events": events, "executor": executor}, incident_id)


TRIAGE_AND_DIAGNOSIS = (("triage", 1, "succeeded"), ("diagnosis", 1, "succeeded"))


class Demo:
    def __init__(self):
        self.cases = {}
        for item in (
            case(
                1,
                "verifying",
                (
                    *TRIAGE_AND_DIAGNOSIS,
                    ("remediation", 1, "not_started"),
                    ("diagnosis", 2, "succeeded"),
                    ("remediation", 2, "succeeded"),
                    ("verification", 2, None),
                ),
                attempt=2,
                upcoming="verification",
            ),
            case(2, "failed", (*TRIAGE_AND_DIAGNOSIS, ("remediation", 1, "denied"))),
            case(3, "failed", (*TRIAGE_AND_DIAGNOSIS, ("remediation", 1, "unknown")), review=True),
            case(
                6,
                "resolved",
                (
                    *TRIAGE_AND_DIAGNOSIS,
                    ("remediation", 1, "succeeded"),
                    ("verification", 1, "succeeded"),
                ),
            ),
            case(7, "new", (), upcoming="triage"),
        ):
            self.cases[item.incident.id] = item

    async def incidents(self):
        return tuple(item.incident for item in self.cases.values())

    async def detail(self, selected):
        return self.cases[selected]
