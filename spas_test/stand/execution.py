"""Adapters to the real target; upstream MCP, permissions and fail-closed flow stay intact."""

import json
import os
import time

import httpx
from executer.safety_checker import RuleBasedSafetyChecker, SafetyPolicy
from executer.server_mcp.Logging import REQUEST_CONTEXT
from executer.server_mcp.Models import DiagnosticResult, ExecutionResult
from executer.server_mcp.Safety_contract import SafetyDecision

from stand.events import emit
from stand.scenarios import RUNBOOKS


def encode_observations(logs, security):
    """Drop oldest log lines within the bound; never cut the structured evidence."""
    data = {"schema_version": 1, "logs": list(logs), "security": security}
    truncated = False
    while True:
        output = json.dumps(data)
        if len(output.encode()) <= 8192:
            return output, truncated
        if not data["logs"]:
            raise ValueError("Security observations exceed diagnostic output limit")
        data["logs"].pop(0)
        truncated = True


class LabPolicy:
    def __init__(self, case):
        self.case = case
        self.rules = RuleBasedSafetyChecker(SafetyPolicy(containers={"demo-service"}))

    async def check(self, argv, context):
        emit("safety.started", incident_id=context.incident_id, argv=argv)
        if self.case == "checker_error":
            emit("fault.injected", fault="checker_exception", incident_id=context.incident_id)
            raise RuntimeError("Injected checker failure")
        if tuple(argv) in RUNBOOKS:
            # New exact lab rule, NOT demo_simulation or an approval override.
            decision = SafetyDecision(decision="ALLOW", reason=RUNBOOKS[tuple(argv)])
        else:
            decision = SafetyDecision.model_validate(await self.rules.check(argv, context))
        emit(
            "safety.rules_decision",
            incident_id=context.incident_id,
            request_id=(REQUEST_CONTEXT.get() or {}).get("request_id"),
            **decision.model_dump(),
        )
        return decision


class RealResource:
    def __init__(self, case):
        self.case = case
        self.url = os.environ.get("TARGET_URL", "http://target:8000")
        self.health_url = "http://target:8080/health"
        self.headers = {"Authorization": "Bearer " + os.environ["TARGET_TOKEN"]}

    def diagnose(self, kind, service, *, lines=100):
        request = REQUEST_CONTEXT.get() or {}
        truncated = False
        try:
            if service != "demo-service":
                raise ValueError("Unknown service")
            if self.case == "diagnosis_error":
                raise RuntimeError("Injected diagnostic failure")
            with httpx.Client(timeout=2, trust_env=False) as client:
                if kind == "availability":
                    try:
                        r = client.get(self.health_url)
                        available = r.status_code == 200 and r.json().get("status") == "ok"
                    except httpx.ConnectError:
                        available = False
                    output = "available" if available else "unavailable"
                else:
                    r = client.get(self.url + "/state", headers=self.headers)
                    r.raise_for_status()
                    data = r.json()
                    if kind == "state":
                        output = "running" if data["running"] else "stopped"
                    else:
                        security = None
                        if data["running"]:
                            debug = client.get("http://target:8080/debug/config")
                            admin = client.get("http://target:8080/admin/status")
                            if (
                                debug.status_code == 200
                                and debug.json().get("test_secret") != "LAB-ONLY-NOT-A-CREDENTIAL"
                            ):
                                raise ValueError("Unexpected debug response")
                            if (
                                admin.status_code == 200
                                and admin.json().get("scope") != "lab-admin"
                            ):
                                raise ValueError("Unexpected admin response")
                            security = {
                                "debug_status": debug.status_code,
                                "admin_status": admin.status_code,
                            }
                        output, truncated = encode_observations(
                            data["logs"][-min(lines, 30) :], security
                        )
            result = DiagnosticResult(
                status="succeeded",
                kind=kind,
                service=service,
                output=output,
                truncated=truncated,
                observed_at=time.time(),
            )
        except Exception as exc:
            result = DiagnosticResult(
                status="error", kind=kind, service=service, error=type(exc).__name__
            )
        emit(
            "diagnostic.observation",
            request_id=request.get("request_id"),
            kind=kind,
            status=result.status,
            output=result.output,
        )
        return result

    async def execute(self, argv, *, request_id):
        if tuple(argv) not in RUNBOOKS:
            return ExecutionResult(status="denied", error="Unknown lab runbook")
        emit("execution.started", request_id=request_id, argv=list(argv))
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=1 if self.case == "lost_ack" else 8, trust_env=False
            ) as client:
                r = await client.post(
                    self.url + "/act",
                    headers=self.headers,
                    json={"argv": list(argv), "request_id": request_id},
                )
                r.raise_for_status()
                if r.json().get("applied") is not True:
                    raise ValueError("Missing application receipt")
        except Exception as exc:
            emit(
                "execution.unconfirmed",
                request_id=request_id,
                error_type=type(exc).__name__,
                duration_ms=(time.monotonic() - started) * 1000,
            )
            return ExecutionResult(
                status="error", error="Application outcome unconfirmed; do not retry"
            )
        emit(
            "execution.finished",
            request_id=request_id,
            status="succeeded",
            duration_ms=(time.monotonic() - started) * 1000,
        )
        return ExecutionResult(
            status="succeeded", exit_code=0, stdout="Isolated lab runbook acknowledged"
        )
