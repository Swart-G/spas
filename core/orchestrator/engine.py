import asyncio
import logging
from collections.abc import Mapping
from inspect import iscoroutinefunction
from math import isfinite
from types import MappingProxyType
from uuid import UUID

from core.incidents.demo import DESCRIPTION, REPAIR, ROOT_CAUSES, RUNBOOK, STOPPED, TITLE
from core.incidents.journal import identifier
from core.incidents.models import Incident, IncidentStatus
from shared.contracts.agents import Agent, validate_agent_result
from shared.contracts.knowledge import MAX_INCIDENT_SOURCES
from shared.contracts.messages import AgentMessage, AgentResult, RoleEnum, StageEnum
from shared.contracts.workflow import DiagnosisData, RemediationData, VerificationData
from shared.time import utc_now

logger = logging.getLogger(__name__)


class Orchestrator:
    """Coordinates processing steps for incidents."""

    def __init__(
        self,
        agent_timeout: float = 10.0,
        *,
        cleanup_timeout: float = 10.0,
        agents: Mapping[RoleEnum, Agent] | None = None,
        journal=None,
    ):
        self.storage: dict[UUID, Incident] = {}
        self.agent_timeout = agent_timeout
        self.cleanup_timeout = cleanup_timeout
        self.journal = journal
        self.journal_failed = False

        self._agents: dict[RoleEnum, Agent] = {}
        if agents is not None:
            for role, agent in agents.items():
                self._validate_agent(role, agent)
                self._agents[role] = agent

        # Prevent concurrent processing of the same incident.
        self._locks: dict[UUID, asyncio.Lock] = {}
        # Keep unfinished agents alive and prevent overlap after a cleanup timeout.
        self._active_agents: dict[UUID, asyncio.Task[AgentResult]] = {}

    @property
    def agents(self) -> Mapping[RoleEnum, Agent]:
        """Registered agents; modifications go through the validated registration API."""
        return MappingProxyType(self._agents)

    @staticmethod
    def _validate_agent(role: RoleEnum, agent: Agent) -> None:
        if not isinstance(role, RoleEnum) or role == RoleEnum.ORCHESTRATOR:
            raise ValueError("Agent role must be TRIAGE, DIAGNOSTIC or REMEDIATION")
        agent_role = getattr(agent, "role", None)
        if not isinstance(agent_role, RoleEnum) or agent_role != role:
            raise ValueError("Agent role does not match its registration")
        if not iscoroutinefunction(getattr(agent, "process", None)):
            raise TypeError("Agent must implement async process(AgentMessage) -> AgentResult")

    def register_agent(self, agent: Agent, *, replace: bool = False) -> None:
        """Register a structural implementation; replacing a role must be explicit."""
        role = getattr(agent, "role", None)
        self._validate_agent(role, agent)
        if role in self._agents and not replace:
            raise ValueError(f"Agent already registered for {role.value}")
        self._agents[role] = agent

    def unregister_agent(self, role: RoleEnum) -> Agent:
        """Remove future routing; an already running task still belongs to its agent."""
        return self._agents.pop(role)

    @property
    def agent_timeout(self) -> float:
        return self._agent_timeout

    @agent_timeout.setter
    def agent_timeout(self, value: float) -> None:
        if not isfinite(value) or value <= 0:
            raise ValueError("agent_timeout must be finite and greater than zero")
        self._agent_timeout = value

    @property
    def cleanup_timeout(self) -> float:
        return self._cleanup_timeout

    @cleanup_timeout.setter
    def cleanup_timeout(self, value: float) -> None:
        if not isfinite(value) or value <= 0:
            raise ValueError("cleanup_timeout must be finite and greater than zero")
        self._cleanup_timeout = value

    def restore(self):
        self.storage = self.journal.restore()
        self._locks = {key: asyncio.Lock() for key in self.storage}

    async def create_incident(
        self, title: str, description: str, *, key: UUID | None = None
    ) -> Incident:
        if key in self.storage:
            return self.storage[key]
        fields = {"incident_id": key} if key else {}
        if self.journal is not None:
            title, description = TITLE, DESCRIPTION
        incident = Incident(title=title, description=description, **fields)
        self._save(incident, "created")
        self.storage[incident.incident_id] = incident
        self._locks[incident.incident_id] = asyncio.Lock()
        return incident

    async def execute_next_step(self, incident_id: UUID) -> None:
        incident = self.storage.get(incident_id)
        if incident is None:
            raise ValueError(f"Incident not found: {incident_id}")

        async with self._locks[incident_id]:
            await self._execute_step(incident)

    async def process_incident(self, incident_id: UUID) -> Incident:
        """Run remaining stages once, stopping on failure or cancellation."""
        incident = self.storage.get(incident_id)
        if incident is None:
            raise ValueError(f"Incident not found: {incident_id}")
        async with self._locks[incident_id]:
            # At most one extra diagnosis and one extra remediation.
            for _ in range(len(StageEnum) + 2):
                if not await self._execute_step(incident):
                    break
        return incident

    async def _execute_step(self, incident: Incident) -> bool:
        incident_id = incident.incident_id
        active_agent = self._active_agents.get(incident_id)
        if active_agent is not None and not active_agent.done():
            return False
        if incident.status in (IncidentStatus.RESOLVED, IncidentStatus.FAILED):
            return False
        if self.journal_failed:
            raise RuntimeError("The incident journal needs recovery before processing")

        stage = incident.next_stage
        previous_status = incident.status
        if self.journal is not None and stage == StageEnum.REMEDIATION:
            if any(item.reconciliation_required for item in self.storage.values()):
                incident.update_status(IncidentStatus.FAILED)
                incident.last_error = "awaiting_reconciliation"
                self._save(incident, "blocked", stage=stage, reason=incident.last_error)
                return False
        message = None
        dispatched = False
        checkpoint = "finished"
        reason = None

        caller = asyncio.current_task()
        cancel_requests = caller.cancelling() if caller is not None else 0

        def caller_was_cancelled() -> bool:
            return caller is not None and caller.cancelling() > cancel_requests

        agent_task = None
        try:
            message = self._prepare_message(incident)
            agent = self._agents.get(message.receiver)
            if agent is None:
                raise ValueError(f"No agent registered for {message.receiver.value}")
            self._validate_agent(message.receiver, agent)
            self._save(incident, "dispatch", message=message)
            dispatched = True
            if stage == StageEnum.TRIAGE:
                incident.update_status(IncidentStatus.INVESTIGATING)
            incident.last_error = None
            loop = asyncio.get_running_loop()
            execution_deadline = loop.time() + self.agent_timeout
            deadline = asyncio.timeout_at(execution_deadline)
            async with deadline:
                # Eager task factories may execute the agent during creation.
                agent_task = asyncio.create_task(agent.process(message))
                self._active_agents[incident_id] = agent_task
                agent_task.add_done_callback(lambda task: self._agent_finished(incident_id, task))
                # Caller/deadline cancellation interrupts only this wait.
                # The agent is cancelled once, outside the execution timer.
                await asyncio.wait({agent_task})
                result = agent_task.result()

            if caller_was_cancelled():
                raise asyncio.CancelledError
            if deadline.expired() or loop.time() >= execution_deadline:
                # Never accept a result after the execution deadline expired.
                raise TimeoutError("Agent processing timed out")

            result = validate_agent_result(message, result)
            if self.journal is not None and stage == StageEnum.REMEDIATION:
                if self._can_replan(incident, result):
                    incident.history.append(result)
                    incident.remediation_plan = result.output_data["plan"]
                    incident.execution_results = list(result.output_data["execution_results"])
                    incident.update_status(IncidentStatus.INVESTIGATING)
                    incident.next_stage = StageEnum.DIAGNOSIS
                    incident.attempt += 1
                    checkpoint, reason = "replan", "fixture_not_started"
                    return True
                if not result.is_success and not self._confirmed_no_action(result):
                    incident.reconciliation_required = True
                    reason = "execution_unconfirmed"
            self._handle_agent_result(incident, result, message)
            if reason:
                incident.last_error = reason
            return incident.status != IncidentStatus.FAILED

        except asyncio.CancelledError:
            completed = await self._stop_agent(agent_task)
            retryable = completed and stage != StageEnum.REMEDIATION
            incident.update_status(previous_status if retryable else IncidentStatus.FAILED)
            incident.last_error = (
                None if retryable else "Agent cancellation left cleanup or remediation unconfirmed"
            )
            if self.journal is not None and dispatched and stage == StageEnum.REMEDIATION:
                incident.reconciliation_required = True
                reason = incident.last_error = "execution_unconfirmed"
            raise

        except Exception as exc:
            cancelled = caller_was_cancelled()
            completed = await self._stop_agent(agent_task)
            incident.update_status(
                previous_status
                if cancelled and completed and stage != StageEnum.REMEDIATION
                else IncidentStatus.FAILED
            )
            incident.last_error = str(exc) or type(exc).__name__
            if self.journal is not None and dispatched and stage == StageEnum.REMEDIATION:
                incident.reconciliation_required = True
                reason = incident.last_error = "execution_unconfirmed"
            if caller_was_cancelled():
                # Cancellation received during cleanup must also propagate.
                raise asyncio.CancelledError from exc
            logger.error("Incident %s failed: %s", incident_id,
                         type(exc).__name__ if self.journal is not None else incident.last_error)
            return False
        finally:
            if not self.journal_failed:
                self._save(incident, checkpoint, message=message, stage=stage, reason=reason)

    def _save(self, incident, kind, **metadata):
        if self.journal is not None:
            if self.journal_failed:
                raise RuntimeError("The incident journal needs recovery before processing")
            try:
                self.journal.save(incident, kind, **metadata)
            except Exception:
                self.journal_failed = True
                raise

    @staticmethod
    def _confirmed_no_action(result):
        plan = result.output_data.get("plan", {})
        receipts = result.output_data.get("execution_results", ())
        if not isinstance(plan, Mapping) or plan.get("runbook") != RUNBOOK:
            return False
        if plan.get("actions") != [list(REPAIR)] or len(receipts) != 1:
            return False
        receipt = receipts[0]
        return (isinstance(receipt, Mapping) and receipt.get("argv") == list(REPAIR)
                and receipt.get("status") in ("denied", "approval_required", "not_started")
                and receipt.get("safety_checked") is True and identifier(receipt.get("request_id")))

    @classmethod
    def _can_replan(cls, incident, result):
        return (not result.is_success and incident.attempt == 1 and incident.root_cause == STOPPED
                and cls._confirmed_no_action(result)
                and result.output_data["execution_results"][0]["status"] == "not_started")

    async def observe(self, incident_id):
        message = AgentMessage(incident_id=incident_id, receiver=RoleEnum.DIAGNOSTIC,
                               stage=StageEnum.DIAGNOSIS, task_description="Observe demo service")
        async with asyncio.timeout(self.agent_timeout):
            observed = await self._agents[RoleEnum.DIAGNOSTIC].process(message)
            result = validate_agent_result(message, observed)
        if not result.is_success:
            raise ValueError("Diagnostics unavailable")
        return message, DiagnosisData.model_validate(dict(result.output_data))

    def _prepare_message(self, incident: Incident) -> AgentMessage:
        config = {
            StageEnum.TRIAGE: (
                IncidentStatus.NEW,
                RoleEnum.TRIAGE,
                "Выдели ключевые метрики инцидента.",
            ),
            StageEnum.DIAGNOSIS: (
                IncidentStatus.INVESTIGATING,
                RoleEnum.DIAGNOSTIC,
                "Определи причину сбоя.",
            ),
            StageEnum.REMEDIATION: (
                IncidentStatus.REMEDIATING,
                RoleEnum.REMEDIATION,
                "Выполни исправление по результатам диагностики.",
            ),
            StageEnum.VERIFICATION: (
                IncidentStatus.VERIFYING,
                RoleEnum.DIAGNOSTIC,
                "Проверь результат исправления и состояние сервиса.",
            ),
        }
        if incident.next_stage is None:
            raise ValueError("Non-terminal incident has no pending stage")
        expected, receiver, description = config[incident.next_stage]
        if incident.status != expected:
            raise ValueError("Incident status does not match its next stage")
        if incident.next_stage in (
            StageEnum.REMEDIATION,
            StageEnum.VERIFICATION,
        ) and not (incident.root_cause and incident.root_cause.strip()):
            raise ValueError("A diagnosis is required before remediation or verification")
        if incident.next_stage == StageEnum.VERIFICATION and not (
            incident.action_taken and incident.action_taken.strip()
        ):
            raise ValueError("A recorded action is required before verification")
        knowledge = {}
        if incident.next_stage == StageEnum.DIAGNOSIS and self.journal is not None:
            candidates = self.journal.similar(
                STOPPED, exclude=incident.incident_id, limit=MAX_INCIDENT_SOURCES
            )
            knowledge["knowledge_candidates"] = [
                item.model_dump(mode="json") for item in candidates
            ]
        return AgentMessage(
            incident_id=incident.incident_id,
            receiver=receiver,
            stage=incident.next_stage,
            task_description=description,
            payload={
                "text": incident.description,
                "title": incident.title,
                "metrics": incident.metrics_log,
                "root_cause": incident.root_cause,
                "action_taken": incident.action_taken,
                "plan": incident.remediation_plan,
                "execution_results": incident.execution_results,
                "history": [item.model_dump(mode="json") for item in incident.history],
                "attempt": incident.attempt,
                "knowledge_refs": [str(case) for case in incident.knowledge_refs],
                **knowledge,
            },
        )

    async def _stop_agent(self, task: asyncio.Task[AgentResult] | None) -> bool:
        """Confirm error-free termination within a separate cleanup deadline."""
        if task is None:
            return True
        if task.done():
            return self._completed_without_error(task)
        if not task.cancelling():
            task.cancel()

        # A fixed deadline bounds cleanup even if the caller is cancelled again.
        # asyncio.wait's timeout/cancellation never propagates into its tasks.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cleanup_timeout
        while not task.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            try:
                done, _ = await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError:
                continue
            if not done:
                return False
        # The event loop may have been blocked while the agent finished. A done
        # task is not proof that cleanup was confirmed within the allowed time.
        return loop.time() <= deadline and self._completed_without_error(task)

    @staticmethod
    def _completed_without_error(task: asyncio.Task[AgentResult]) -> bool:
        # An exception during teardown leaves resource release unconfirmed.
        return task.cancelled() or task.exception() is None

    def _agent_finished(self, incident_id: UUID, task: asyncio.Task[AgentResult]) -> None:
        if self._active_agents.get(incident_id) is task:
            del self._active_agents[incident_id]
        if not task.cancelled():
            # Observe late failures after cleanup timeout; never commit late results.
            task.exception()

    @staticmethod
    def _handle_agent_result(
        incident: Incident, result: AgentResult, message: AgentMessage
    ) -> None:
        if result.stage == StageEnum.REMEDIATION:
            incident.remediation_plan = result.output_data.get("plan", {})
            incident.execution_results = list(result.output_data.get("execution_results", []))
        if not result.is_success:
            incident.history.append(result)
            incident.last_error = result.error_message or "Agent reported a failed result"
            incident.update_status(IncidentStatus.FAILED)
            return

        # Validate stage-specific output before committing any history or fields.
        if result.stage == StageEnum.TRIAGE:
            incident.metrics_log = {**incident.metrics_log, **result.output_data}
            incident.next_stage = StageEnum.DIAGNOSIS
        elif result.stage == StageEnum.DIAGNOSIS:
            data = DiagnosisData.model_validate(result.model_dump()["output_data"])
            evidence = data.knowledge_evidence
            refs = []
            if evidence is not None:
                supplied = message.payload.get("knowledge_candidates", ())
                ids = {item["incident_id"] for item in supplied}
                cited = evidence.incidents.source_ids + evidence.incidents.conflicting_source_ids
                if ROOT_CAUSES[evidence.cause] != data.root_cause or any(
                    str(item) not in ids for item in cited
                ):
                    raise ValueError("Invalid Diagnostic knowledge provenance")
                if evidence.cause == "ordinary_stop":
                    refs = list(evidence.incidents.source_ids)
            incident.knowledge_refs = refs
            incident.metrics_log = {**incident.metrics_log, **data.metrics}
            incident.root_cause = data.root_cause
            incident.update_status(IncidentStatus.REMEDIATING)
            incident.next_stage = StageEnum.REMEDIATION
        elif result.stage == StageEnum.REMEDIATION:
            data = RemediationData.model_validate(result.model_dump()["output_data"])
            incident.metrics_log = {**incident.metrics_log, **data.metrics}
            incident.action_taken = data.action_taken
            incident.update_status(IncidentStatus.VERIFYING)
            incident.next_stage = StageEnum.VERIFICATION
        elif result.stage == StageEnum.VERIFICATION:
            data = VerificationData.model_validate(dict(result.output_data))
            incident.metrics_log = {**incident.metrics_log, **data.metrics}
            incident.verification = data.model_dump()
            incident.update_status(
                IncidentStatus.RESOLVED if data.resolved else IncidentStatus.FAILED
            )
            if data.resolved:
                incident.next_stage = None
            else:
                incident.last_error = data.details
        incident.history.append(result)
        incident.updated_at = utc_now()
