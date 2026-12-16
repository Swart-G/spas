"""Production orchestration contracts with a bounded, explicit demo runbook."""

import asyncio
import time
from math import isfinite
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from agents.worker.planner import RemediationPlan
from core.incidents.demo import (
    HEALTHY,
    HOLD_LOG,
    MAINTENANCE_HOLD,
    REPAIR,
    ROOT_CAUSES,
    RUNBOOK,
    SERVICE,
    STOPPED,
    STOPPED_LOG,
    UNREADY,
    UNREADY_LOG,
)
from core.incidents.knowledge import search_allowed_instructions, search_verified_incidents
from executer.server_mcp.Models import DiagnosticResult, ExecutionResult
from shared.contracts.knowledge import (
    MAX_INCIDENT_SOURCES,
    DiagnosticKnowledgeEvidence,
    InstructionSearchEvidence,
    VerifiedIncidentSource,
)
from shared.contracts.messages import AgentMessage, AgentResult, RoleEnum, StageEnum

CANDIDATES = TypeAdapter(list[VerifiedIncidentSource])


class TriageAgent:
    role = RoleEnum.TRIAGE

    async def process(self, message):
        validate(message, self.role, {StageEnum.TRIAGE})
        return reply(message, {"service": "demo-service", "scenario": "isolated-simulation"})


def validate(message, role, stages):
    AgentMessage.model_validate(message.model_dump())
    if (
        message.receiver != role
        or message.sender != RoleEnum.ORCHESTRATOR
        or message.stage not in stages
    ):
        raise ValueError("Invalid agent routing or stage")


def reply(message, data, error=None):
    return AgentResult(
        message_id=message.message_id,
        incident_id=message.incident_id,
        sender=message.receiver,
        stage=message.stage,
        is_success=error is None,
        output_data=data,
        error_message=error,
    )


def context(message):
    data = {"incident_id": str(message.incident_id), "reason": message.stage.value}
    if message.stage == StageEnum.REMEDIATION:
        data["attempt"] = message.payload.get("attempt", 1)
    return data


class DiagnosticAgent:
    role = RoleEnum.DIAGNOSTIC

    def __init__(self, executor, *, stability_seconds=0.0):
        self.executor = executor
        if not isfinite(stability_seconds) or stability_seconds < 0:
            raise ValueError("Invalid stability interval")
        self.stability_seconds = stability_seconds

    async def process(self, message):
        validate(message, self.role, {StageEnum.DIAGNOSIS, StageEnum.VERIFICATION})
        result = await self._observe(message)
        if (
            message.stage == StageEnum.VERIFICATION
            and message.payload.get("execution_results")
            and self.stability_seconds
            and result.is_success
            and result.output_data.get("resolved") is True
        ):
            await asyncio.sleep(self.stability_seconds)
            return await self._observe(message)
        return result

    async def _observe(self, message):
        observations = {}
        for tool, expected_kind in (
            ("get_service_state", "state"),
            ("get_service_logs", "logs"),
            ("check_service_availability", "availability"),
        ):
            data = DiagnosticResult.model_validate(
                await self.executor.call(
                    tool,
                    {
                        "service": "demo-service",
                        "context": context(message),
                    },
                )
            )
            now = time.time()
            if (
                data.status != "succeeded"
                or data.service != "demo-service"
                or data.kind != expected_kind
                or data.observed_at is None
                or not isfinite(data.observed_at)
                or not -5 <= now - data.observed_at <= 30
            ):
                return reply(message, {}, "Diagnostics unavailable")
            observations[data.kind] = data.output
        state = observations["state"]
        availability = observations["availability"]
        unready = (
            state == "running" and availability == "unavailable"
            and observations["logs"] == UNREADY_LOG
        )
        if observations["logs"] == UNREADY_LOG and not unready:
            return reply(message, {}, "Contradictory readiness evidence")
        if not unready and (state, availability) not in {
            ("running", "available"),
            ("stopped", "unavailable"),
        }:
            return reply(message, {}, "Unsupported or inconsistent service observations")
        healthy = availability == "available"
        hold = observations["logs"] == HOLD_LOG
        stop_evidence = observations["logs"] in (STOPPED_LOG, HOLD_LOG)
        if (healthy and hold) or (not healthy and not unready and not stop_evidence):
            return reply(message, {}, "Unsupported or inconsistent service observations")
        if message.stage == StageEnum.VERIFICATION:
            output = {
                "resolved": healthy,
                "details": "Service available" if healthy else "Service remains unavailable",
                "metrics": observations,
            }
        else:
            cause = "unready" if unready else ("healthy" if healthy else "maintenance_hold" if hold else "ordinary_stop")
            output = {
                "root_cause": ROOT_CAUSES[cause],
                "metrics": {**observations, "healthy": healthy},
            }
            if "knowledge_candidates" in message.payload:
                candidates = message.model_dump()["payload"]["knowledge_candidates"]
                sources = self._verified_sources(candidates, message.incident_id)
                evidence = DiagnosticKnowledgeEvidence(
                    cause=cause,
                    incidents=search_verified_incidents(cause, sources),
                    instructions=InstructionSearchEvidence(
                        source_ids=tuple(item.id for item in search_allowed_instructions(cause)),
                    ),
                )
                output["knowledge_evidence"] = evidence.model_dump(mode="json")
        return reply(message, output)

    @staticmethod
    def _verified_sources(candidates, incident_id):
        if not isinstance(candidates, list) or len(candidates) > MAX_INCIDENT_SOURCES:
            return []
        try:
            return [item for item in CANDIDATES.validate_python(candidates)
                    if item.incident_id != incident_id]
        except ValidationError:
            return []


class WorkerAgent:
    role = RoleEnum.REMEDIATION

    def __init__(self, planner, executor):
        self.planner, self.executor = planner, executor
        self.attempted = set()

    async def process(self, message):
        validate(message, self.role, {StageEnum.REMEDIATION})
        attempt = message.payload.get("attempt", 1)
        if type(attempt) is not int or attempt not in (1, 2):
            return reply(message, {}, "Invalid remediation attempt")
        key = (message.incident_id, attempt)
        if key in self.attempted:
            return reply(message, {}, "Remediation already attempted; outcome may be unknown")
        if len(self.attempted) >= 10000:
            return reply(message, {}, "Worker attempt ledger is full")
        self.attempted.add(key)
        cause = message.payload.get("root_cause")
        if cause == MAINTENANCE_HOLD:
            return reply(message, {"action_taken": "Maintenance hold preserved"})
        if cause not in {STOPPED, UNREADY, HEALTHY}:
            return reply(message, {}, "No approved runbook for this diagnosis")
        refs = list(message.payload.get("knowledge_refs", ())) if cause == STOPPED else []
        try:
            valid_refs = len(refs) <= 3 and all(str(UUID(ref)) == ref for ref in refs)
        except (ValueError, TypeError, AttributeError):
            valid_refs = False
        if not valid_refs:
            return reply(message, {}, "Invalid knowledge references")
        problem = cause
        if cause in {UNREADY, STOPPED}:
            label = "unready" if cause == UNREADY else "ordinary_stop"
            instruction, = search_allowed_instructions(label)
            problem += f". Approved procedure {instruction.id}: " + ". ".join(instruction.procedure)
        if refs:
            problem += (
                f". Verified prior {SERVICE} recoveries for {RUNBOOK}: {', '.join(refs)}. "
                "Use as planning context and confirm against current observations."
            )
        proposal = await self.planner.create_plan(problem)
        proposal = RemediationPlan.model_validate(proposal.model_dump())
        # Natural language is advisory. Only this operator-authored runbook
        # compiles to argv; neither LLM text nor incident description is parsed.
        commands = [] if cause == HEALTHY else [list(REPAIR)]
        plan = {
            "proposal": proposal.model_dump(),
            "actions": commands,
            "runbook": RUNBOOK,
        }
        results = []
        for argv in commands:
            try:
                result = ExecutionResult.model_validate(
                    await self.executor.call(
                        "execute_command",
                        {
                            "command": argv,
                            "context": context(message),
                        },
                    ),
                    strict=True,
                )
            except Exception:
                results.append({"status": "unknown", "argv": argv})
                return reply(
                    message,
                    {"plan": plan, "execution_results": results},
                    "Execution outcome unknown; automatic retry is forbidden",
                )
            results.append({"argv": argv, **result.model_dump()})
            if result.status != "succeeded" or not result.safety_checked or result.exit_code != 0:
                return reply(
                    message,
                    {"plan": plan, "execution_results": results},
                    "Execution was not confirmed successful",
                )
        return reply(
            message,
            {
                "plan": plan,
                "execution_results": results,
                "action_taken": "Simulated repair executed" if commands else "No change required",
            },
        )
