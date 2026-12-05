"""Local incident API shared by the standalone launcher and Compose."""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from math import isfinite
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse

from core.incidents.demo import DESCRIPTION, HEALTHY, ROOT_CAUSES, STOPPED, TITLE
from core.incidents.journal import Journal, NoteInput, safe_snapshot
from core.incidents.knowledge import ALLOWED_INSTRUCTIONS
from core.orchestrator.engine import Orchestrator
from shared.contracts.knowledge import InstructionID
from shared.time import utc_now

Key = Annotated[UUID | None, Header(alias="Idempotency-Key")]
Limit = Annotated[int, Query(ge=1, le=100)]


class IncidentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default=TITLE, min_length=1, max_length=200)
    description: str = Field(default=DESCRIPTION, min_length=1, max_length=4000)


def create_public_app(agents, *, journal: Journal | None = None, executor=None, interval=0.0):
    if not isfinite(interval) or interval < 0 or 0 < interval < 1:
        raise ValueError("SPAS detector interval must be zero or at least one second")
    orchestrator = Orchestrator(agent_timeout=45, cleanup_timeout=5, agents=agents, journal=journal)
    operation = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            if journal is not None:
                stack.enter_context(journal.owner())
                orchestrator.restore()
            if executor is not None:
                await stack.enter_async_context(executor.router.lifespan_context(executor))
            worker = asyncio.create_task(watch()) if interval else None
            try:
                yield
            finally:
                if worker is not None:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

    app = FastAPI(
        title="СПАС · локальные инциденты", lifespan=lifespan, docs_url=None, redoc_url=None
    )
    app.state.orchestrator = orchestrator

    if journal is not None:
        app.add_middleware(
            TrustedHostMiddleware,
            allowed_hosts=["localhost", "127.0.0.1", "orchestrator", "testserver"],
        )

        @app.middleware("http")
        async def reject_cross_origin_changes(request: Request, call_next):
            if request.method == "POST":
                origin = request.headers.get("origin")
                expected = f"{request.url.scheme}://{request.headers.get('host')}"
                if request.headers.get("sec-fetch-site") == "cross-site" or (
                    origin is not None and origin != expected
                ):
                    return JSONResponse(
                        {"detail": "Local same-origin request required"}, status_code=403
                    )
            return await call_next(request)

    def view(incident):
        return safe_snapshot(incident) if journal is not None else incident

    def find(incident_id):
        incident = orchestrator.storage.get(incident_id)
        if incident is None:
            raise HTTPException(404, "Unknown incident")
        return incident

    async def create(title, description, key):
        if key not in orchestrator.storage and len(orchestrator.storage) >= 10000:
            raise HTTPException(503, "Incident capacity reached")
        return await orchestrator.create_incident(title, description, key=key)

    async def observe(incident_id):
        try:
            message, observation = await orchestrator.observe(incident_id)
        except Exception as exc:
            raise HTTPException(503, "Validated simulator observation unavailable") from exc
        if observation.root_cause not in ROOT_CAUSES.values():
            raise HTTPException(503, "Unsupported simulator observation")
        return message, observation

    @app.get("/health")
    async def health():
        if orchestrator.journal_failed:
            raise HTTPException(503, "Incident journal needs recovery")
        return {"status": "ok", "component": "orchestrator"}

    @app.post("/incidents", status_code=201)
    async def create_incident(body: IncidentRequest, key: Key = None):
        async with operation:
            return view(await create(body.title, body.description, key))

    async def detect_once(key, already_observed=False):
        async with operation:
            if key in orchestrator.storage:
                incident = orchestrator.storage[key]
            else:
                candidate = key or uuid4()
                message, observation = await observe(candidate)
                if observation.root_cause == HEALTHY:
                    return {"observed": "running", "incident": None}
                awaiting_review = any(
                    item.reconciliation_required for item in orchestrator.storage.values()
                )
                if already_observed or (key is None and awaiting_review):
                    return {"observed": "stopped", "incident": None}
                incident = await create(TITLE, DESCRIPTION, candidate)
                orchestrator._save(incident, "detected", message=message)
            return {
                "observed": "stopped",
                "incident": view(await orchestrator.process_incident(incident.incident_id)),
            }

    async def watch():
        observed_stopped = False
        while not orchestrator.journal_failed:
            await asyncio.sleep(interval)
            try:
                result = await detect_once(None, already_observed=observed_stopped)
                observed_stopped = result["observed"] == "stopped"
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Simulator detector paused: %s", type(exc).__name__
                )

    @app.post("/incidents/detect")
    async def detect(key: Key = None):
        # A manual, unkeyed request still records a blocked incident for the operator.
        return await detect_once(key or uuid4())

    @app.get("/incidents/{incident_id}")
    async def get_incident(incident_id: UUID):
        return view(find(incident_id))

    @app.post("/incidents/{incident_id}/process")
    async def process_incident(incident_id: UUID):
        async with operation:
            find(incident_id)
            return view(await orchestrator.process_incident(incident_id))

    if journal is None:
        return app

    @app.get("/incidents")
    async def list_incidents(limit: Limit = 30, offset: Annotated[int, Query(ge=0)] = 0):
        return journal.list(limit, offset)

    @app.get("/incidents/{incident_id}/audit")
    async def incident_audit(incident_id: UUID):
        incident = safe_snapshot(find(incident_id))
        return {
            "events": journal.events(incident_id),
            "executor": journal.execution_audit(incident_id),
            "diagnostic_knowledge": [
                {
                    "message_id": stage["message_id"],
                    "evidence": stage["output_data"]["knowledge_evidence"],
                }
                for stage in incident["history"]
                if "knowledge_evidence" in stage["output_data"]
            ],
        }

    @app.get("/incidents/{incident_id}/notes")
    async def get_notes(incident_id: UUID):
        find(incident_id)
        return journal.notes(incident_id)

    @app.post("/incidents/{incident_id}/notes", status_code=201)
    async def add_note(incident_id: UUID, body: NoteInput, key: Key = None):
        find(incident_id)
        try:
            return journal.add_note(incident_id, body.observation, key)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/knowledge/search")
    async def search(symptom: Literal["stopped", "healthy"], limit: Limit = 10):
        return journal.similar(STOPPED if symptom == "stopped" else HEALTHY, limit=limit)

    @app.get("/knowledge/runbooks/{instruction_id}")
    async def runbook(instruction_id: InstructionID):
        return asdict(next(item for item in ALLOWED_INSTRUCTIONS if item.id == instruction_id))

    @app.get("/knowledge/notes")
    async def search_notes(
        observation: Literal[
            "confirmed_outage", "confirmed_recovery", "follow_up_needed", "false_alarm"
        ],
        limit: Limit = 30,
    ):
        return journal.find_notes(observation, limit)

    @app.post("/incidents/{incident_id}/reconcile")
    async def reconcile(incident_id: UUID):
        async with operation:
            incident = find(incident_id)
            if incident.reconciliation_required:
                message, observation = await observe(incident_id)
                incident.reconciliation_required = False
                incident.updated_at = utc_now()
                state = "running" if observation.root_cause == HEALTHY else "stopped"
                try:
                    orchestrator._save(
                        incident, "reconciled", message=message, reason=f"operator_reviewed_{state}"
                    )
                except Exception:
                    incident.reconciliation_required = True
                    raise
            return view(incident)

    @app.get("/incident-metrics")
    async def metrics():
        return journal.metrics()

    return app
