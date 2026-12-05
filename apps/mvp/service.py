"""Entry point for independently deployed MVP services."""

import hmac
import os

from fastapi import FastAPI, HTTPException, Request

from agents.http import HttpAgent
from agents.worker.planner import GatewayPlanner, StubPlanner
from apps.mvp.agents import DiagnosticAgent, TriageAgent, WorkerAgent
from apps.mvp.client import ExecutorClient
from apps.mvp.executor import configured_executor
from apps.mvp.public import create_public_app
from core.incidents.journal import Journal
from shared.contracts import AgentMessage, RoleEnum


def create_agent_app(component, agent, token):
    if not token:
        raise ValueError("AGENT_TOKEN must be nonempty")
    app = FastAPI()
    app.state.agent = agent

    @app.get("/health")
    async def health():
        return {"status": "ok", "component": component}

    @app.post("/process")
    async def process(message: AgentMessage, request: Request):
        if not hmac.compare_digest(
            request.headers.get("authorization", "").encode("utf-8"),
            ("Bearer " + token).encode("utf-8"),
        ):
            raise HTTPException(401, "Unauthorized")
        return await agent.process(message)

    return app


def create_app():
    component = os.environ.get("SPAS_COMPONENT", "orchestrator")
    if component == "executor":
        path = os.environ.get("SPAS_EXECUTION_DB")
        return configured_executor(
            os.environ["DIAGNOSTIC_TOKEN"],
            os.environ["WORKER_TOKEN"],
            journal=Journal(path) if path else None,
            fixture=os.environ.get("SPAS_DEMO_FIXTURE", "recovery"),
            advisor=os.environ.get("SPAS_SAFETY_ADVISOR", "disabled"),
            advisor_url=os.environ.get("SPAS_SAFETY_ADVISOR_URL"),
            advisor_model=os.environ.get("SPAS_SAFETY_ADVISOR_MODEL"),
        )

    if component in {"diagnostic", "worker"}:
        executor = ExecutorClient(
            os.environ.get("EXECUTOR_URL", "http://executor:8000") + f"/{component}/mcp",
            os.environ[component.upper() + "_TOKEN"],
        )
        if component == "diagnostic":
            agent = DiagnosticAgent(executor)
        else:
            mode = os.environ.get("PLANNER_MODE", "stub")
            if mode not in {"stub", "gateway"}:
                raise ValueError("PLANNER_MODE must be stub or gateway")
            planner = (
                StubPlanner()
                if mode == "stub"
                else GatewayPlanner(
                    base_url=os.environ.get("GATEWAY_URL", "http://gateway:8008"),
                    model=os.environ["GATEWAY_MODEL"],
                    api_key=os.environ["GATEWAY_API_KEY"],
                    allow_insecure_http=True,
                    timeout=15,
                )
            )
            agent = WorkerAgent(planner, executor)
        return create_agent_app(component, agent, os.environ["AGENT_TOKEN"])

    if component != "orchestrator":
        raise ValueError("Unknown SPAS_COMPONENT")
    agents = {
        RoleEnum.TRIAGE: TriageAgent(),
        RoleEnum.DIAGNOSTIC: HttpAgent(
            RoleEnum.DIAGNOSTIC,
            os.environ.get("DIAGNOSTIC_URL", "http://diagnostic:8000/process"),
            request_timeout=40,
            token=os.environ["DIAGNOSTIC_AGENT_TOKEN"],
        ),
        RoleEnum.REMEDIATION: HttpAgent(
            RoleEnum.REMEDIATION,
            os.environ.get("WORKER_URL", "http://worker:8000/process"),
            request_timeout=40,
            token=os.environ["WORKER_AGENT_TOKEN"],
        ),
    }
    path = os.environ.get("SPAS_INCIDENT_DB")
    return create_public_app(
        agents,
        journal=Journal(path) if path else None,
        interval=float(os.environ.get("SPAS_DETECT_INTERVAL", "0")),
    )
