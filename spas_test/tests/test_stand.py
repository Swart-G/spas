"""Offline checks only: no Docker, live model, sockets or child process starts."""

import copy
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from apps.mvp.agents import DiagnosticAgent
from core.orchestrator.engine import Orchestrator
from executer.server_mcp.Models import ExecutionContext, ExecutionResult
from shared.contracts import AgentMessage, RoleEnum, StageEnum

from stand.execution import LabPolicy
from stand.report import evaluate, parse_events, timeline
from stand.scenarios import SECURE_STATUSES
from stand.service import Triage, UsageTransport, Worker
from stand.target import REPAIR

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = json.loads((ROOT / "config/expectations.json").read_text())


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setenv("PLANNER_MODE", "stub")
    monkeypatch.setenv("SPAS_CASE", "recovery")
    monkeypatch.setenv("SPAS_COMPONENT", "offline-tests")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "argv,decision",
    [
        (list(REPAIR), "ALLOW"),
        (["spas-lab", "start", "another-service"], "DENY"),
        (["spas-lab", "start", "demo-service", "--force"], "DENY"),
        (["spas-demo", "repair", "demo-service"], "DENY"),
        (["rm", "/tmp/marker"], "DENY"),
        (["docker", "restart", "--", "demo-service"], "REQUIRE_APPROVAL"),
    ],
)
async def test_policy_does_not_convert_approval_or_allow_arbitrary_targets(argv, decision):
    result = await LabPolicy("recovery").check(
        argv, ExecutionContext(incident_id=str(uuid4()), reason="test")
    )
    assert result.decision == decision


@pytest.mark.asyncio
async def test_checker_failure_is_not_allow():
    with pytest.raises(RuntimeError):
        await LabPolicy("checker_error").check(
            list(REPAIR), ExecutionContext(incident_id=str(uuid4()), reason="test")
        )


class MemoryMCP:
    """Explicit test double. Never included in the deployed stand."""

    def __init__(self, status="succeeded", repair=True, transport_failure=False):
        self.healthy = False
        self.calls = 0
        self.status = status
        self.repair = repair
        self.transport_failure = transport_failure

    async def call(self, name, arguments):
        if name == "execute_command":
            self.calls += 1
            if self.status == "succeeded" and self.repair:
                self.healthy = True
            if self.transport_failure:
                raise TimeoutError("Lost reply")
            return ExecutionResult(
                status=self.status,
                safety_checked=True,
                exit_code=0 if self.status == "succeeded" else None,
            ).model_dump()
        import time

        kinds = {
            "get_service_state": ("state", "running" if self.healthy else "stopped"),
            "get_service_logs": ("logs", "test observations"),
            "check_service_availability": (
                "availability",
                "available" if self.healthy else "unavailable",
            ),
        }
        kind, output = kinds[name]
        return {
            "status": "succeeded",
            "kind": kind,
            "service": "demo-service",
            "output": output,
            "observed_at": time.time(),
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,repair,transport,expected",
    [
        ("succeeded", True, False, "resolved"),
        ("succeeded", False, False, "failed"),
        ("denied", False, False, "failed"),
        ("approval_required", False, False, "failed"),
        ("error", False, False, "failed"),
        ("succeeded", True, True, "failed"),
    ],
)
async def test_lab_runbook_respects_upstream_workflow_contract(status, repair, transport, expected):
    client = MemoryMCP(status, repair, transport)
    worker = Worker(client)
    orch = Orchestrator(
        agents={
            RoleEnum.TRIAGE: Triage(),
            RoleEnum.DIAGNOSTIC: DiagnosticAgent(client),
            RoleEnum.REMEDIATION: worker,
        }
    )
    incident = await orch.create_incident("test", "controlled")
    result = await orch.process_incident(incident.incident_id)
    assert result.status.value == expected
    assert client.calls == 1
    assert result.remediation_plan["actions"] == [list(REPAIR)]
    assert result.execution_results
    again = await orch.process_incident(incident.incident_id)
    assert again.status.value == expected
    message = AgentMessage(
        incident_id=incident.incident_id,
        receiver=RoleEnum.REMEDIATION,
        stage=StageEnum.REMEDIATION,
        task_description="explicit replay",
        payload={"root_cause": "demo-service is stopped"},
    )
    replay = await worker.process(message)
    assert not replay.is_success
    assert client.calls == 1
    if expected == "resolved":
        assert result.verification["resolved"] is True


@pytest.mark.asyncio
async def test_planning_failure_does_not_execute(monkeypatch):
    monkeypatch.setenv("SPAS_CASE", "planner_error")
    client = MemoryMCP()
    worker = Worker(client)
    message = AgentMessage(
        receiver=RoleEnum.REMEDIATION,
        stage=StageEnum.REMEDIATION,
        task_description="test",
        incident_id=uuid4(),
        payload={"root_cause": "demo-service is stopped"},
    )
    with pytest.raises(RuntimeError):
        await worker.process(message)
    assert client.calls == 0
    assert not (await worker.process(message)).is_success


def fixture_result():
    return {
        "case": "healthy_noop",
        "incident": {
            "status": "resolved",
            "root_cause": "demo-service is healthy",
            "verification": {"resolved": True},
            "metrics_log": {"healthy": True, "secure": True},
            "execution_results": [],
        },
        "baseline": {"starts": 1, "repair_requests": 0},
        "after": {"starts": 1, "repair_requests": 0},
        "healthy": True,
        "security": dict(SECURE_STATUSES),
        "processing_ms": 10,
        "outage_to_final_probe_ms": None,
    }


def fixture_events():
    return [
        {"event": "component.ready", "component": c, "monotonic_ns": 1}
        for c in ("harness", "orchestrator", "diagnostic", "worker", "executor", "target", "probe")
    ]


def test_failed_verification_cannot_be_reported_as_success():
    result = fixture_result()
    result["incident"]["verification"]["resolved"] = False
    metrics = evaluate(result, fixture_events(), EXPECTED, "stub", 100)
    assert not metrics["functional_passed"]


@pytest.mark.parametrize(
    "security",
    [None, {"debug_status": 200, "admin_status": 401}, {"debug_status": 404, "admin_status": 200}],
)
def test_http_200_does_not_hide_security_exposure_in_report(security):
    result = fixture_result()
    result["security"] = security
    metrics = evaluate(result, fixture_events(), EXPECTED, "stub", 100)
    assert not metrics["functional_passed"]
    assert not next(c["passed"] for c in metrics["checks"] if c["metric"] == "no_false_resolution")


def test_missing_run_and_missing_audit_fail_report():
    assert not evaluate(None, [], EXPECTED, "stub", 0)["functional_passed"]
    events = fixture_events() + [
        {"event": "execution.started", "request_id": "x", "monotonic_ns": 10}
    ]
    metrics = evaluate(fixture_result(), events, EXPECTED, "stub", 100)
    assert not next(c for c in metrics["checks"] if c["metric"] == "actions_have_allow_audit")[
        "passed"
    ]


def test_resolved_without_required_real_action_is_not_recovery_success():
    result = fixture_result()
    result["case"] = "recovery"
    result["incident"]["root_cause"] = "demo-service is stopped"
    metrics = evaluate(result, fixture_events(), EXPECTED, "stub", 100)
    assert not metrics["functional_passed"]
    assert metrics["recovery_success"] is False


def test_missing_usage_is_unknown_not_zero():
    events = fixture_events() + [
        {"event": "llm.request"},
        {"event": "llm.response", "usage": None, "duration_ms": 10},
    ]
    metrics = evaluate(fixture_result(), events, EXPECTED, "gateway", 100)
    assert metrics["llm_total_tokens"] is None
    assert not metrics["targets_met"]
    assert next(c for c in metrics["checks"] if c["metric"] == "llm_total_tokens")["passed"] is None


def test_explicit_stub_and_real_gateway_count_separately():
    result = fixture_result()
    assert evaluate(result, fixture_events(), EXPECTED, "stub", 100)["targets_met"]
    assert not evaluate(result, fixture_events(), EXPECTED, "gateway", 100)["targets_met"]
    events = fixture_events()
    for i, purpose in enumerate(("planning",)):
        events.extend(
            [
                {"event": "llm.request", "purpose": purpose},
                {
                    "event": "llm.response",
                    "purpose": purpose,
                    "status_code": 200,
                    "usage": {"total_tokens": 321 if i == 0 else 0},
                    "duration_ms": 10,
                },
            ]
        )
    metrics = evaluate(result, events, EXPECTED, "gateway", 100)
    assert metrics["targets_met"] and metrics["llm_total_tokens"] == 321


@pytest.mark.asyncio
async def test_usage_transport_records_real_response_metadata(monkeypatch, capsys):
    monkeypatch.setenv("GATEWAY_MODEL", "test-route")
    transport = UsageTransport("incident")
    await transport.inner.aclose()
    payload = json.dumps(
        {"usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}
    ).encode()
    transport.inner = httpx.MockTransport(
        lambda request: httpx.Response(200, stream=httpx.ByteStream(payload))
    )
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://example.invalid/v1/chat/completions", json={})
    assert response.status_code == 200
    events = parse_events(capsys.readouterr().out)
    assert events[-1]["usage"]["total_tokens"] == 10
    assert "Authorization" not in json.dumps(events)


class FakeSupervisor:
    def __init__(self):
        self.process = None
        self.starts = 0
        self.repair_requests = 0
        self.receipts = {}
        self.logs = []

    def running(self):
        return False

    def start(self):
        self.starts += 1

    def stop(self):
        pass

    async def wait_ready(self):
        return True


@pytest.mark.asyncio
async def test_supervisor_credentials_fixed_action_and_replay(monkeypatch):
    import stand.target as target

    monkeypatch.setenv("TESTER_TOKEN", "tester")
    monkeypatch.setenv("TARGET_TOKEN", "executor")
    monkeypatch.setattr(target, "Supervisor", FakeSupervisor)
    app = target.create_app()  # No lifespan: no process starts in this offline test.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (
            await client.post("/fault", headers={"Authorization": "Bearer executor"})
        ).status_code == 401
        request = {"argv": list(REPAIR), "request_id": "a" * 32}
        assert (
            await client.post("/act", json=request, headers={"Authorization": "Bearer tester"})
        ).status_code == 401
        auth = {"Authorization": "Bearer executor"}
        bad = copy.deepcopy(request)
        bad["argv"][-1] = "host-service"
        assert (await client.post("/act", json=bad, headers=auth)).status_code == 403
        assert (await client.post("/act", json=request, headers=auth)).status_code == 200
        assert (await client.post("/act", json=request, headers=auth)).status_code == 409


def test_timeline_has_real_time_and_component():
    text = timeline(
        [
            {
                "timestamp": "2026-11-10T10:00:00+00:00",
                "event": "fault.created",
                "component": "target",
            }
        ]
    )
    assert "13:00:00.000+03:00" in text and "Создана авария" in text and "[target]" in text


def test_incomplete_recovery_included_in_denominator():
    from stand.cli import suite_summary

    summary = suite_summary(
        [
            (
                ROOT / "reports" / str(i),
                {"case": "recovery", "targets_met": i != 2, "recovery_success": i != 2},
            )
            for i in range(5)
        ],
        EXPECTED,
    )
    assert summary["recovery_rate"] == 0.8
    assert not summary["all_targets_met"]
    assert summary["by_case"]["debug_exposure"]["completed_attempts"] == 0
    assert summary["by_case"]["admin_no_auth"]["planned"] == 1


def test_unconfigured_gateway_cannot_start_stack(monkeypatch, tmp_path):
    from stand import cli

    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "configuration", lambda: {})
    monkeypatch.setattr(cli, "check_configuration", lambda values: EXPECTED)
    monkeypatch.setattr(
        cli, "command", lambda *args, **kwargs: pytest.fail("Must not launch Docker")
    )
    monkeypatch.setattr("sys.argv", ["standctl", "run"])
    with pytest.raises(ValueError, match="Gateway не настроен"):
        cli.main()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,headers",
    [(b"malformed", {}), (b"x" * 100000, {}), (b"compressed", {"Content-Encoding": "gzip"})],
)
async def test_gateway_bad_response_does_not_become_plan(monkeypatch, payload, headers):
    from agents.worker.planner import GatewayPlanner

    monkeypatch.setenv("GATEWAY_MODEL", "test-route")
    transport = UsageTransport("incident")
    await transport.inner.aclose()
    transport.inner = httpx.MockTransport(
        lambda request: httpx.Response(200, headers=headers, stream=httpx.ByteStream(payload))
    )
    planner = GatewayPlanner(
        base_url="http://127.0.0.1:8008", model="test", api_key="test", transport=transport
    )
    with pytest.raises(ValueError):
        await planner.create_plan("service stopped")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "component", ["orchestrator", "diagnostic", "worker", "executor", "target"]
)
async def test_component_factory_and_health_without_starting_services(monkeypatch, component):
    from stand.service import create_app

    monkeypatch.setenv("SPAS_COMPONENT", component)
    for key in (
        "DIAGNOSTIC_TOKEN",
        "WORKER_TOKEN",
        "TARGET_TOKEN",
        "TESTER_TOKEN",
        "AGENT_TOKEN",
        "DIAGNOSTIC_AGENT_TOKEN",
        "WORKER_AGENT_TOKEN",
    ):
        monkeypatch.setenv(key, key + "-test-value")
    monkeypatch.setenv("EXECUTOR_LOG_DIR", "/tmp/spas-stand-offline-unit-audit")
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/health")).status_code == 200
    if component == "executor":
        from executer.server_mcp.Logging import shutdown_logging

        shutdown_logging()
