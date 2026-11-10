"""Network deployment of upstream orchestration and diagnostics with a real lab runbook."""

import hmac
import json
import os
import time
from uuid import UUID

import httpx
from agents.http import HttpAgent
from agents.worker.planner import (
    MAX_GATEWAY_RESPONSE_BYTES,
    GatewayPlanner,
    RemediationPlan,
    StubPlanner,
)
from apps.mvp.agents import context, reply, validate
from apps.mvp.client import ExecutorClient
from apps.mvp.executor import CheckedChain, create_executor_app
from core.orchestrator.engine import Orchestrator
from executer.server_mcp.Models import ExecutionResult
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from shared.contracts import AgentMessage, RoleEnum, StageEnum

from stand.events import emit, install_audit_bridge
from stand.execution import LabPolicy, RealResource
from stand.models import FreshDiagnostic, SafetyAnalyzer
from stand.scenarios import CAUSE_ACTIONS


class UsageTransport(httpx.AsyncBaseTransport):
    """Observe actual Gateway usage without replacing the upstream Planner parser."""

    def __init__(self, incident_id, *, model=None, purpose="planning"):
        self.inner = httpx.AsyncHTTPTransport(retries=0)
        self.incident_id = incident_id
        self.model = model or os.environ["GATEWAY_MODEL"]
        self.purpose = purpose

    async def handle_async_request(self, request):
        started = time.monotonic()
        emit("llm.request", incident_id=self.incident_id, model=self.model, purpose=self.purpose)
        response = None
        try:
            response = await self.inner.handle_async_request(request)
            encodings = response.headers.get_list("content-encoding", split_commas=True)
            if any(encoding.strip().lower() != "identity" for encoding in encodings):
                raise ValueError("Compressed Gateway response is not supported")
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > MAX_GATEWAY_RESPONSE_BYTES:
                    raise ValueError("Gateway response exceeds the upstream response limit")
                body.extend(chunk)
            try:
                data = json.loads(body)
                raw_usage = data.get("usage") if isinstance(data, dict) else None
                usage = {
                    k: raw_usage[k]
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                    if isinstance(raw_usage, dict)
                    and type(raw_usage.get(k)) is int
                    and raw_usage[k] >= 0
                }
                if isinstance(raw_usage, dict) and not usage:
                    incoming = raw_usage.get("input_tokens")
                    outgoing = raw_usage.get("output_tokens")
                    if (
                        type(incoming) is int
                        and type(outgoing) is int
                        and incoming >= 0
                        and outgoing >= 0
                    ):
                        usage = {
                            "prompt_tokens": incoming,
                            "completion_tokens": outgoing,
                            "total_tokens": incoming + outgoing,
                        }
            except (ValueError, TypeError):
                usage = {}
                data = {}
            emit(
                "llm.response",
                incident_id=self.incident_id,
                status_code=response.status_code,
                duration_ms=(time.monotonic() - started) * 1000,
                usage=usage or None,
                model=self.model,
                purpose=self.purpose,
                gateway_request_id=response.headers.get("x-request-id")
                or (data.get("id") if isinstance(data, dict) else None),
            )
            return httpx.Response(
                response.status_code, headers=response.headers, content=bytes(body)
            )
        except Exception as exc:
            emit(
                "llm.error",
                incident_id=self.incident_id,
                error_type=type(exc).__name__,
                model=self.model,
                purpose=self.purpose,
                duration_ms=(time.monotonic() - started) * 1000,
            )
            raise
        finally:
            if response is not None:
                await response.aclose()

    async def aclose(self):
        await self.inner.aclose()


class Planner:
    async def create_plan(self, cause, incident_id):
        mode = os.environ["PLANNER_MODE"]
        started = time.monotonic()
        emit("planner.started", incident_id=incident_id, mode=mode)
        try:
            if os.environ["SPAS_CASE"] == "planner_error":
                raise RuntimeError("Injected planning failure")
            if mode == "stub":
                planner = StubPlanner()
            elif mode == "gateway":
                planner = GatewayPlanner(
                    base_url=os.environ["GATEWAY_URL"],
                    model=os.environ["GATEWAY_MODEL"],
                    api_key=os.environ["GATEWAY_API_KEY"],
                    timeout=25,
                    allow_insecure_http=True,
                    transport=UsageTransport(incident_id),
                )
            else:
                raise ValueError("Unsupported planner mode")
            result = await planner.create_plan(cause)
            result = RemediationPlan.model_validate(result.model_dump())
            emit(
                "planner.finished",
                incident_id=incident_id,
                duration_ms=(time.monotonic() - started) * 1000,
                proposal=result.model_dump(),
            )
            return result
        except Exception as exc:
            emit(
                "planner.failed",
                incident_id=incident_id,
                error_type=type(exc).__name__,
                duration_ms=(time.monotonic() - started) * 1000,
            )
            raise


class MCPClient(ExecutorClient):
    async def call(self, name, arguments):
        incident_id = arguments["context"]["incident_id"]
        started = time.monotonic()
        emit("mcp.call", incident_id=incident_id, tool=name, stage=arguments["context"]["reason"])
        try:
            result = await super().call(name, arguments)
        except Exception as exc:
            emit("mcp.error", incident_id=incident_id, tool=name, error_type=type(exc).__name__)
            raise
        emit(
            "mcp.result",
            incident_id=incident_id,
            tool=name,
            request_id=result.get("request_id"),
            status=result.get("status"),
            duration_ms=(time.monotonic() - started) * 1000,
        )
        return result


class Triage:
    role = RoleEnum.TRIAGE

    async def process(self, message):
        validate(message, self.role, {StageEnum.TRIAGE})
        return reply(message, {"service": "demo-service", "scenario": "real-isolated-process"})


class Worker:
    """Same plan/receipt contract and one-attempt rule; operator-authored lab action."""

    role = RoleEnum.REMEDIATION

    def __init__(self, client):
        self.client = client
        self.attempted = set()
        self.planner = Planner()

    async def process(self, message):
        validate(message, self.role, {StageEnum.REMEDIATION})
        incident_id = str(message.incident_id)
        if message.incident_id in self.attempted or len(self.attempted) >= 10000:
            emit("worker.replay_rejected", incident_id=incident_id)
            return reply(message, {}, "Already attempted; automatic retry forbidden")
        self.attempted.add(message.incident_id)
        cause = message.payload.get("root_cause")
        if cause not in CAUSE_ACTIONS:
            return reply(message, {}, "No trusted runbook")
        proposal = await self.planner.create_plan(cause, incident_id)
        action = CAUSE_ACTIONS[cause]
        argv = list(action) if action else None
        case = os.environ["SPAS_CASE"]
        if case == "deny":
            argv = ["rm", "/tmp/spas-lab-marker"]
        elif case == "approval":
            argv = ["docker", "restart", "--", "demo-service"]
        commands = [argv] if argv else []
        plan = {
            "proposal": proposal.model_dump(),
            "actions": commands,
            "runbook": "isolated-http-runbooks-v2",
        }
        emit("worker.plan", incident_id=incident_id, plan=plan)
        results = []
        for command in commands:
            try:
                result = ExecutionResult.model_validate(
                    await self.client.call(
                        "execute_command", {"command": command, "context": context(message)}
                    ),
                    strict=True,
                )
            except Exception:
                results.append({"status": "unknown", "argv": command})
                return reply(
                    message,
                    {"plan": plan, "execution_results": results},
                    "Execution outcome unknown; retry forbidden",
                )
            results.append({"argv": command, **result.model_dump()})
            if result.status != "succeeded" or not result.safety_checked or result.exit_code != 0:
                return reply(
                    message,
                    {"plan": plan, "execution_results": results},
                    "Execution not confirmed; retry forbidden",
                )
        return reply(
            message,
            {
                "plan": plan,
                "execution_results": results,
                "action_taken": "Real lab runbook application acknowledged"
                if commands
                else "No change required",
            },
        )


class TracedAgent:
    def __init__(self, agent):
        self.agent, self.role = agent, agent.role

    async def process(self, message):
        details = {
            "incident_id": str(message.incident_id),
            "message_id": str(message.message_id),
            "stage": message.stage.value,
        }
        started = time.monotonic()
        emit("agent.started", **details)
        try:
            result = await self.agent.process(message)
            emit(
                "agent.finished",
                **details,
                success=result.is_success,
                root_cause=result.output_data.get("root_cause"),
                resolved=result.output_data.get("resolved"),
                duration_ms=(time.monotonic() - started) * 1000,
            )
            return result
        except Exception as exc:
            emit(
                "agent.failed",
                **details,
                error_type=type(exc).__name__,
                duration_ms=(time.monotonic() - started) * 1000,
            )
            raise


def create_app():
    component = os.environ["SPAS_COMPONENT"]
    case = os.environ["SPAS_CASE"]
    if component == "target":
        from stand.target import create_app as target_app

        return target_app()
    if component == "executor":
        app = create_executor_app(
            os.environ["DIAGNOSTIC_TOKEN"],
            os.environ["WORKER_TOKEN"],
            resource=RealResource(case),
            checker=CheckedChain(
                LabPolicy(case),
                SafetyAnalyzer() if os.environ["PLANNER_MODE"] == "gateway" else None,
            ),
        )
        install_audit_bridge()
        # Upstream health label says simulation. Replace only this endpoint.
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != "/health"]

        @app.get("/health")
        async def executor_health():
            return {"status": "ok", "component": "executor", "mode": "real-isolated-process"}

        emit("component.ready", mode="real-isolated-process")
        return app
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"status": "ok", "component": component}

    if component in {"diagnostic", "worker"}:
        role = (
            "diagnostic"
            if component == "diagnostic" or case == "diagnostic_permissions"
            else "worker"
        )
        client = MCPClient(
            "http://executor:8000/" + role + "/mcp", os.environ[role.upper() + "_TOKEN"], timeout=12
        )
        agent = TracedAgent(
            FreshDiagnostic(client) if component == "diagnostic" else Worker(client)
        )
        token = os.environ["AGENT_TOKEN"]
        if not token:
            raise ValueError("Agent token is required")

        @app.post("/process")
        async def process(message: AgentMessage, request: Request):
            if not hmac.compare_digest(
                request.headers.get("authorization", "").encode(), ("Bearer " + token).encode()
            ):
                raise HTTPException(401, "Unauthorized")
            return await agent.process(message)

        emit(
            "component.ready",
            planner_mode=os.environ.get("PLANNER_MODE") if component == "worker" else None,
        )
        return app
    if component != "orchestrator":
        raise ValueError("Unknown component")
    orchestrator = Orchestrator(
        agent_timeout=45,
        cleanup_timeout=5,
        agents={
            RoleEnum.TRIAGE: TracedAgent(Triage()),
            RoleEnum.DIAGNOSTIC: HttpAgent(
                RoleEnum.DIAGNOSTIC,
                "http://diagnostic:8000/process",
                request_timeout=40,
                token=os.environ["DIAGNOSTIC_AGENT_TOKEN"],
            ),
            RoleEnum.REMEDIATION: HttpAgent(
                RoleEnum.REMEDIATION,
                "http://worker:8000/process",
                request_timeout=40,
                token=os.environ["WORKER_AGENT_TOKEN"],
            ),
        },
    )

    class IncidentRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        title: str = Field(min_length=1, max_length=200)
        description: str = Field(min_length=1, max_length=4000)

    @app.post("/incidents", status_code=201)
    async def create(body: IncidentRequest):
        if len(orchestrator.storage) >= 10000:
            raise HTTPException(503, "Incident capacity reached")
        incident = await orchestrator.create_incident(body.title, body.description)
        emit(
            "incident.created", incident_id=str(incident.incident_id), status=incident.status.value
        )
        return incident

    @app.get("/incidents/{incident_id}")
    async def get(incident_id: UUID):
        if incident_id not in orchestrator.storage:
            raise HTTPException(404, "Unknown incident")
        return orchestrator.storage[incident_id]

    @app.post("/incidents/{incident_id}/process")
    async def process(incident_id: UUID):
        await get(incident_id)
        started = time.monotonic()
        emit("incident.processing_started", incident_id=str(incident_id))
        result = await orchestrator.process_incident(incident_id)
        emit(
            "incident.finished",
            incident_id=str(incident_id),
            status=result.status.value,
            duration_ms=(time.monotonic() - started) * 1000,
        )
        return result

    emit("component.ready")
    return app
