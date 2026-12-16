"""Read-only queries over verified A2A snapshots and an explicit local instruction catalog."""

from collections.abc import Sequence
from dataclasses import dataclass

from core.incidents.demo import MAINTENANCE_HOLD, RUNBOOK, SERVICE, STOPPED, UNREADY
from shared.contracts.knowledge import (
    MAX_INCIDENT_SOURCES,
    DiagnosticCause,
    IncidentSearchEvidence,
    InstructionID,
    VerifiedIncidentSource,
)


@dataclass(frozen=True)
class Instruction:
    id: InstructionID
    service: str
    cause: DiagnosticCause
    diagnosis: str
    procedure: tuple[str, ...]


RECOVERY_INSTRUCTION = Instruction(
    id=RUNBOOK,
    service=SERVICE,
    cause="ordinary_stop",
    diagnosis=STOPPED,
    procedure=(
        "Confirm stopped and unavailable using fresh observations",
        "Ask Executor for the fixed simulator transition under current policy",
        "Read running and available independently before resolving",
    ),
)
MAINTENANCE_INSTRUCTION = Instruction(
    id="demo-maintenance-hold-v1",
    service=SERVICE,
    cause="maintenance_hold",
    diagnosis=MAINTENANCE_HOLD,
    procedure=(
        "Confirm the current maintenance hold observation",
        "Leave the simulator stopped and report the hold to the operator",
    ),
)
READINESS_INSTRUCTION = Instruction(
    id="demo-readiness-v1",
    service=SERVICE,
    cause="unready",
    diagnosis=UNREADY,
    procedure=(
        "Confirm a live local demo process reporting HTTP 503",
        "Replace only the unready demo instance via Executor",
        "Recheck the new process before closing the incident",
    ),
)
ALLOWED_INSTRUCTIONS = (RECOVERY_INSTRUCTION, MAINTENANCE_INSTRUCTION, READINESS_INSTRUCTION)


def search_verified_incidents(
    cause: DiagnosticCause, candidates: Sequence[VerifiedIncidentSource]
) -> IncidentSearchEvidence:
    # Current verified incident sources represent the ordinary stop of this simulator.
    # A maintenance hold has the same symptom but cannot reuse those recoveries.
    ids = tuple(dict.fromkeys(source.incident_id for source in candidates[:MAX_INCIDENT_SOURCES]))
    return IncidentSearchEvidence(
        source_ids=ids if cause == "ordinary_stop" else (),
        conflicting_source_ids=ids if cause == "maintenance_hold" else (),
    )


def search_allowed_instructions(cause: DiagnosticCause) -> tuple[Instruction, ...]:
    return tuple(item for item in ALLOWED_INSTRUCTIONS if item.cause == cause)
