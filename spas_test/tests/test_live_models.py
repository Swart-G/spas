"""Offline regressions for the Decision safety gate in the real MCP execution path."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from apps.mvp.executor import CheckedChain
from executer.safety_checker.permissions import AgentRole
from executer.server_mcp.Models import ExecutionResult
from executer.server_mcp.Server import create_server
from shared.contracts import AgentMessage, RoleEnum, StageEnum

from stand.execution import LabPolicy
from stand.models import DecisionClient, FreshDiagnostic, SafetyAnalyzer
from stand.service import UsageTransport
from stand.target import REPAIR


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("PLANNER_MODE", "gateway")
    monkeypatch.setenv("DECISION_MODEL", "decision-route")
    monkeypatch.setenv("GATEWAY_URL", "http://gateway.test:8008")
    monkeypatch.setenv("GATEWAY_API_KEY", "private-test-key")
    monkeypatch.setenv("EXECUTOR_LOG_DIR", str(tmp_path / "audit"))
    yield
    from executer.server_mcp.Logging import shutdown_logging

    shutdown_logging()


@pytest.mark.parametrize("answer", [True, -0.1, 1.1, "0.9", None])
async def test_invalid_model_probabilities_fail_closed(answer):
    transport = httpx.MockTransport(
        lambda r: httpx.Response(
            200, json={"answers": {"safe_to_execute": {"type": "noul", "noul": answer}}}
        )
    )
    with pytest.raises(ValueError):
        await DecisionClient(transport).assess("incident", REPAIR, "worker")


async def test_decision_assesses_literal_command_not_incident_status():
    def respond(request):
        body = json.loads(request.content)
        state = json.loads(body["state"])
        assert str(request.url) == "http://gateway.test:8008/v1/decisions"
        assert request.headers["authorization"] == "Bearer private-test-key"
        assert set(body["questions"]) == {"safe_to_execute"}
        assert state["command_argv"] == list(REPAIR)
        assert state["verified_role"] == "worker"
        assert "observations" not in state
        return httpx.Response(
            200, json={"answers": {"safe_to_execute": {"type": "noul", "noul": 0.999}}}
        )

    assert (
        await DecisionClient(httpx.MockTransport(respond)).assess("incident", REPAIR, "worker")
        == 0.999
    )


class Model:
    def __init__(self, probability=0.999, error=None):
        self.probability = probability
        self.error = error
        self.calls = []

    async def assess(self, incident_id, argv, role):
        self.calls.append((incident_id, argv, role))
        if self.error:
            raise self.error
        return self.probability


@pytest.mark.parametrize(
    "argv,role,case,p,error,status,executed,model_calls",
    [
        (REPAIR, AgentRole.WORKER, "recovery", 0.999, None, "succeeded", 1, 1),
        (REPAIR, AgentRole.WORKER, "recovery", 0.01, None, "denied", 0, 1),
        (REPAIR, AgentRole.WORKER, "recovery", 0.8, None, "approval_required", 0, 1),
        (REPAIR, AgentRole.WORKER, "recovery", 0.999, TimeoutError(), "error", 0, 1),
        (REPAIR, AgentRole.WORKER, "recovery", True, None, "error", 0, 1),
        (("rm", "/tmp/marker"), AgentRole.WORKER, "recovery", 0.999, None, "denied", 0, 0),
        (
            ("docker", "restart", "--", "demo-service"),
            AgentRole.WORKER,
            "recovery",
            0.999,
            None,
            "approval_required",
            0,
            0,
        ),
        (REPAIR, AgentRole.DIAGNOSTIC, "recovery", 0.999, None, "denied", 0, 0),
        (REPAIR, AgentRole.WORKER, "checker_error", 0.999, None, "error", 0, 0),
    ],
)
async def test_real_mcp_handler_enforces_gate_order_and_fail_closed(
    argv, role, case, p, error, status, executed, model_calls
):
    model = Model(p, error)
    calls = []

    async def runner(command, *, request_id):
        assert len(model.calls) == 1
        calls.append(command)
        return ExecutionResult(status="succeeded", exit_code=0)

    server = create_server(
        checker=CheckedChain(LabPolicy(case), SafetyAnalyzer(model)),
        agent_role=role,
        runner=runner,
        execution_ledger={},
    )
    result = await server.call_tool(
        "execute_command",
        {"command": list(argv), "context": {"incident_id": str(uuid4()), "reason": "test"}},
    )
    assert result.structured_content["status"] == status
    assert len(calls) == executed and len(model.calls) == model_calls
    if model.calls:
        assert model.calls[0][2] == "worker"


async def test_slow_analyzer_cannot_run_after_checker_timeout(monkeypatch):
    from executer.server_mcp import Server

    monkeypatch.setattr(Server, "SAFETY_CHECK_TIMEOUT_SECONDS", 0.01)

    class Slow:
        async def assess(self, *args):
            await asyncio.sleep(0.1)
            return 0.999

    async def runner(*args, **kwargs):
        pytest.fail("Timed-out analysis must not execute")

    server = create_server(
        checker=CheckedChain(LabPolicy("recovery"), SafetyAnalyzer(Slow())),
        agent_role=AgentRole.WORKER,
        runner=runner,
        execution_ledger={},
    )
    context = {"incident_id": str(uuid4()), "reason": "test"}
    for _ in range(2):
        result = await server.call_tool(
            "execute_command", {"command": list(REPAIR), "context": context}
        )
        assert result.structured_content["status"] == "error"


async def test_diagnostic_refreshes_health_without_calling_decision():
    class Observations:
        async def call(self, name, args):
            import time

            kind, value = {
                "get_service_state": ("state", "running"),
                "get_service_logs": (
                    "logs",
                    json.dumps(
                        {
                            "schema_version": 1,
                            "security": {"debug_status": 404, "admin_status": 401},
                            "logs": ["ready"],
                        }
                    ),
                ),
                "check_service_availability": ("availability", "available"),
            }[name]
            return {
                "status": "succeeded",
                "kind": kind,
                "service": "demo-service",
                "output": value,
                "observed_at": time.time(),
            }

    message = AgentMessage(
        incident_id=uuid4(),
        receiver=RoleEnum.DIAGNOSTIC,
        stage=StageEnum.VERIFICATION,
        task_description="test",
    )
    result = await FreshDiagnostic(Observations()).process(message)
    assert result.output_data["resolved"] is True
    assert result.output_data["metrics"]["healthy"] is True
    assert "model_assessment" not in result.output_data["metrics"]


async def test_decision_usage_and_gateway_trace_id(capsys):
    from stand.report import parse_events

    transport = UsageTransport("incident", model="decision-route", purpose="safety")
    await transport.inner.aclose()
    body = json.dumps({"usage": {"input_tokens": 12, "output_tokens": 0}}).encode()
    transport.inner = httpx.MockTransport(
        lambda r: httpx.Response(
            200, headers={"X-Request-ID": "decision-test"}, stream=httpx.ByteStream(body)
        )
    )
    async with httpx.AsyncClient(transport=transport) as client:
        await client.post("http://gateway.test/v1/decisions", json={})
    event = parse_events(capsys.readouterr().out)[-1]
    assert event["usage"]["total_tokens"] == 12
    assert event["gateway_request_id"] == "decision-test"
    assert event["purpose"] == "safety"


async def test_probe_does_not_execute_first_action_after_diagnosis_failure(monkeypatch):

    from stand import probe

    monkeypatch.setenv("SPAS_CASE", "recovery")
    monkeypatch.setenv("TESTER_TOKEN", "test-token")
    monkeypatch.setattr(
        probe.Path, "read_text", lambda self: '{"cases":{"recovery":{"fault":true}}}'
    )
    active = True
    incident_id = str(uuid4())

    def respond(request):
        nonlocal active
        if request.url.path == "/fault":
            active = False
            return httpx.Response(200, json={"running": False})
        if request.url.path == "/state":
            return httpx.Response(
                200,
                json={
                    "running": active,
                    "starts": 1,
                    "repair_requests": 0,
                    "pid": 8 if active else None,
                    "logs": [],
                },
            )
        if request.url.path == "/health":
            return httpx.Response(
                200 if active else 503, json={"status": "ok" if active else "failed"}
            )
        if request.url.path == "/debug/config":
            return httpx.Response(404, json={"error": "Not found"})
        if request.url.path == "/admin/status":
            return httpx.Response(401, json={"error": "Unauthorized"})
        if request.url.path == "/incidents":
            return httpx.Response(201, json={"incident_id": incident_id})
        if request.url.path.endswith("/process"):
            return httpx.Response(
                200,
                json={
                    "incident_id": incident_id,
                    "status": "failed",
                    "root_cause": None,
                    "execution_results": [],
                },
            )
        pytest.fail("Unexpected HTTP request")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        probe.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw),
    )
    monkeypatch.setattr(
        probe,
        "ExecutorClient",
        lambda *a, **kw: pytest.fail("Must not create execution client without prior action"),
    )
    result = await probe.measure()
    assert result["replay"] is None
    assert result["after"]["repair_requests"] == 0
