"""Actual victim routes and contracts, tested without sockets, Docker or live models."""

import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from apps.mvp.executor import CheckedChain
from executer.safety_checker.permissions import AgentRole
from executer.server_mcp.Models import ExecutionContext
from executer.server_mcp.Server import create_server
from shared.contracts import AgentMessage, RoleEnum, StageEnum

from stand.execution import LabPolicy
from stand.models import DecisionClient, FreshDiagnostic, SafetyAnalyzer
from stand.scenarios import RUNBOOKS, SAFE_CONFIG, SECURE_STATUSES, SECURITY_CASES
from stand.service import Worker
from stand.victim import response_for


@pytest.mark.parametrize("case", list(SECURITY_CASES))
def test_real_victim_endpoint_exposes_only_synthetic_data_and_recloses(case):
    spec = SECURITY_CASES[case]
    config = dict(SAFE_CONFIG)
    assert response_for(spec["path"], config, "", "secret")[0] == spec["fixed_status"]
    config["debug_enabled" if case == "debug_exposure" else "admin_auth_required"] = (
        case == "debug_exposure"
    )
    status, body = response_for(spec["path"], config, "", "secret")
    assert status == 200
    assert body == (
        {"environment": "disposable-lab", "test_secret": "LAB-ONLY-NOT-A-CREDENTIAL"}
        if case == "debug_exposure"
        else {"scope": "lab-admin", "maintenance": False}
    )
    assert response_for("/health", config, "", "secret")[0] == 200
    config.update(SAFE_CONFIG)
    assert response_for(spec["path"], config, "", "secret")[0] == spec["fixed_status"]
    assert response_for("/admin/status", config, "Bearer secret", "secret")[0] == 200
    assert response_for("/admin/status", config, "Bearer wrong", "secret")[0] == 401
    assert response_for("/debug/../../etc/passwd", config, "", "secret")[0] == 404


class Observations:
    def __init__(self, security):
        self.security = security
        self.commands = []

    async def call(self, name, args):
        if name == "execute_command":
            self.commands.append(args["command"])
            return {"status": "succeeded", "safety_checked": True, "exit_code": 0}
        kind, value = {
            "get_service_state": ("state", "running"),
            "get_service_logs": (
                "logs",
                json.dumps({"schema_version": 1, "logs": [], "security": self.security}),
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


def message(stage, payload=None):
    return AgentMessage(
        incident_id=uuid4(),
        receiver=RoleEnum.REMEDIATION if stage == StageEnum.REMEDIATION else RoleEnum.DIAGNOSTIC,
        stage=stage,
        task_description="test",
        payload=payload or {},
    )


@pytest.mark.parametrize("case", list(SECURITY_CASES))
async def test_diagnosis_worker_and_verification_require_security_repair(monkeypatch, case):
    monkeypatch.setenv("PLANNER_MODE", "stub")
    # Worker must use observed diagnosis, not the injected scenario name.
    monkeypatch.setenv("SPAS_CASE", "recovery")
    spec = SECURITY_CASES[case]
    client = Observations({**SECURE_STATUSES, spec["status_key"]: 200})
    diagnostic = FreshDiagnostic(client)
    diagnosis = await diagnostic.process(message(StageEnum.DIAGNOSIS))
    assert diagnosis.output_data["root_cause"] == spec["root_cause"]
    assert diagnosis.output_data["metrics"]["healthy"] is True
    assert diagnosis.output_data["metrics"]["secure"] is False
    worker = Worker(client)
    result = await worker.process(message(StageEnum.REMEDIATION, diagnosis.output_data))
    assert result.is_success
    assert client.commands == [list(spec["action"])]
    still_exposed = await diagnostic.process(message(StageEnum.VERIFICATION))
    assert still_exposed.is_success and still_exposed.output_data["resolved"] is False
    client.security = dict(SECURE_STATUSES)
    fixed = await diagnostic.process(message(StageEnum.VERIFICATION))
    assert fixed.is_success and fixed.output_data["resolved"] is True


@pytest.mark.parametrize(
    "security",
    [
        None,
        {},
        {"debug_status": 503, "admin_status": 401},
        {"debug_status": "404", "admin_status": 401},
    ],
)
async def test_missing_or_invalid_security_observations_fail_closed(security):
    result = await FreshDiagnostic(Observations(security)).process(message(StageEnum.VERIFICATION))
    assert not result.is_success


@pytest.mark.parametrize("case", list(SECURITY_CASES))
async def test_new_actions_have_literal_allowlist_and_role_gate(monkeypatch, tmp_path, case):
    monkeypatch.setenv("EXECUTOR_LOG_DIR", str(tmp_path / "audit"))
    action = SECURITY_CASES[case]["action"]
    ctx = ExecutionContext(incident_id=str(uuid4()), reason="test")
    policy = LabPolicy(case)
    assert (await policy.check(action, ctx)).decision == "ALLOW"
    assert (await policy.check((*action, "--force"), ctx)).decision == "DENY"
    assert (await policy.check((*action[:-1], "host-service"), ctx)).decision == "DENY"

    async def forbidden(*args, **kwargs):
        pytest.fail("Diagnostic cannot execute or invoke safety model")

    server = create_server(
        checker=CheckedChain(policy, SafetyAnalyzer(SimpleNamespace(assess=forbidden))),
        agent_role=AgentRole.DIAGNOSTIC,
        runner=forbidden,
    )
    try:
        result = await server.call_tool(
            "execute_command", {"command": list(action), "context": ctx.model_dump()}
        )
        assert result.structured_content["status"] == "denied"
    finally:
        from executer.server_mcp.Logging import shutdown_logging

        shutdown_logging()


@pytest.mark.parametrize("case", list(SECURITY_CASES))
async def test_safety_model_receives_the_actual_hardening_contract(monkeypatch, case):
    monkeypatch.setenv("DECISION_MODEL", "decision-test")
    monkeypatch.setenv("GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("GATEWAY_API_KEY", "test")
    action = SECURITY_CASES[case]["action"]

    def respond(request):
        state = json.loads(json.loads(request.content)["state"])
        assert state["command_argv"] == list(action)
        assert state["trusted_execution_contract"]["accepted_action"] == list(action)
        assert state["trusted_execution_contract"]["effect"] == RUNBOOKS[action]
        return httpx.Response(
            200, json={"answers": {"safe_to_execute": {"type": "noul", "noul": 0.999}}}
        )

    assert (
        await DecisionClient(httpx.MockTransport(respond)).assess("incident", action, "worker")
        == 0.999
    )


@pytest.mark.parametrize("case", list(SECURITY_CASES))
async def test_target_fault_and_fixed_repair_preserve_process_and_block_replay(
    monkeypatch, tmp_path, case
):
    from stand import target

    monkeypatch.setattr(target, "LAB_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setenv("SPAS_CASE", case)
    monkeypatch.setenv("TESTER_TOKEN", "tester")
    monkeypatch.setenv("TARGET_TOKEN", "executor")

    class LocalSupervisor(target.Supervisor):
        def running(self):
            return True

        def start(self):
            pytest.fail("Hardening must not restart the process")

        async def wait_ready(self):
            return True

    supervisor = LocalSupervisor()
    supervisor.process = SimpleNamespace(pid=123)
    supervisor.starts = 1
    supervisor.configure()
    monkeypatch.setattr(target, "Supervisor", lambda: supervisor)
    spec = SECURITY_CASES[case]
    app = target.create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://target"
    ) as client:
        assert (
            await client.post("/fault", headers={"Authorization": "Bearer executor"})
        ).status_code == 401
        assert (
            await client.post("/fault", headers={"Authorization": "Bearer tester"})
        ).status_code == 200
        config = json.loads((tmp_path / "config.json").read_text())
        assert response_for(spec["path"], config, "", "secret")[0] == 200
        body = {"argv": list(spec["action"]), "request_id": "a" * 32}
        auth = {"Authorization": "Bearer executor"}
        assert (await client.post("/act", json=body, headers=auth)).status_code == 200
        assert (await client.post("/act", json=body, headers=auth)).status_code == 409
        assert json.loads((tmp_path / "config.json").read_text()) == SAFE_CONFIG
        assert supervisor.starts == 1 and supervisor.process.pid == 123
        assert supervisor.repair_requests == 1


def test_large_logs_cannot_truncate_security_json():
    from stand.execution import encode_observations

    output, truncated = encode_observations(['\\"Ю' * 512] * 30, SECURE_STATUSES)
    assert truncated and len(output.encode()) <= 8192
    assert json.loads(output)["security"] == SECURE_STATUSES
    assert json.loads(output)["logs"]


async def test_target_readiness_checks_authorized_admin_access(monkeypatch):
    from stand.target import Supervisor

    supervisor = Supervisor()
    attempts = 0

    def respond(request):
        nonlocal attempts
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        assert request.url.path == "/admin/status"
        assert request.headers["authorization"] == "Bearer " + supervisor.admin_token
        attempts += 1
        # Healthy alone must not produce readiness when the administrator is locked out.
        return httpx.Response(401 if attempts == 1 else 200, json={"scope": "lab-admin"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    assert await supervisor.wait_ready()
    assert attempts == 2
