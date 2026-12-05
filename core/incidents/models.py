from datetime import datetime
from enum import Enum
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from shared.contracts.messages import AgentResult, StageEnum
from shared.contracts.snapshots import SnapshotData
from shared.time import utc_now


class IncidentStatus(str, Enum):
    NEW = "new"
    INVESTIGATING = "investigating"
    REMEDIATING = "remediating"
    VERIFYING = "verifying"
    RESOLVED = "resolved"
    FAILED = "failed"


ALLOWED_TRANSITIONS = {
    IncidentStatus.NEW: {
        IncidentStatus.INVESTIGATING,
        IncidentStatus.FAILED,
    },
    IncidentStatus.INVESTIGATING: {
        # An interrupted triage step can be retried from its initial state.
        IncidentStatus.NEW,
        IncidentStatus.REMEDIATING,
        IncidentStatus.FAILED,
    },
    IncidentStatus.REMEDIATING: {
        IncidentStatus.INVESTIGATING,
        IncidentStatus.VERIFYING,
        IncidentStatus.FAILED,
    },
    IncidentStatus.VERIFYING: {
        IncidentStatus.FAILED,
        IncidentStatus.RESOLVED,
    },
    IncidentStatus.RESOLVED: set(),
    IncidentStatus.FAILED: set(),
}


class Incident(BaseModel):
    """Single source of truth for an incident's state."""

    model_config = ConfigDict(validate_assignment=True)

    incident_id: UUID = Field(default_factory=uuid4)
    title: str
    description: str
    status: IncidentStatus = IncidentStatus.NEW
    next_stage: StageEnum | None = StageEnum.TRIAGE
    metrics_log: SnapshotData = Field(default_factory=dict, validate_default=True)
    root_cause: str | None = None
    action_taken: str | None = None
    remediation_plan: SnapshotData = Field(default_factory=dict, validate_default=True)
    execution_results: list[SnapshotData] = Field(default_factory=list)
    verification: SnapshotData = Field(default_factory=dict, validate_default=True)
    last_error: str | None = None
    history: list[AgentResult] = Field(default_factory=list)
    attempt: int = Field(default=1, ge=1, le=2)
    reconciliation_required: bool = False
    knowledge_refs: list[UUID] = Field(default_factory=list, max_length=3)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    def update_status(self, new_status: IncidentStatus) -> None:
        """Apply a status change only when the transition is allowed."""
        if new_status == self.status:
            return

        if new_status not in ALLOWED_TRANSITIONS[self.status]:
            raise ValueError(
                f"Invalid status transition: "
                f"{self.status.value} -> {new_status.value}"
            )

        self.status = new_status
        self.updated_at = utc_now()
