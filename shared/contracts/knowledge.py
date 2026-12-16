"""Bounded, typed provenance for Diagnostic retrieval."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

MAX_INCIDENT_SOURCES = 3
DiagnosticCause = Literal["healthy", "unready", "ordinary_stop", "maintenance_hold"]
InstructionID = Literal["demo-service-v1", "demo-readiness-v1", "demo-maintenance-hold-v1"]


class VerifiedIncidentSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    incident_id: UUID
    service: Literal["demo-service"] = "demo-service"
    cause: Literal["demo-service is stopped"] = "demo-service is stopped"
    runbook: Literal["demo-service-v1"] = "demo-service-v1"
    outcome: Literal["verified_recovery"] = "verified_recovery"


class IncidentSearchEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["search_verified_incidents"] = "search_verified_incidents"
    source_ids: tuple[UUID, ...] = Field(max_length=MAX_INCIDENT_SOURCES)
    conflicting_source_ids: tuple[UUID, ...] = Field(max_length=MAX_INCIDENT_SOURCES)


class InstructionSearchEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["search_allowed_instructions"] = "search_allowed_instructions"
    source_ids: tuple[InstructionID, ...] = Field(max_length=2)


class DiagnosticKnowledgeEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cause: DiagnosticCause
    incidents: IncidentSearchEvidence
    instructions: InstructionSearchEvidence
