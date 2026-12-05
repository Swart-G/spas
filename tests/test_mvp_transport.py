"""Real HTTP + MCP round trip across four independently running processes."""

import os
import socket
import subprocess
import sys
import time

import httpx
import pytest


@pytest.fixture
def deployed(tmp_path, request):
    processes = []
    logs = []

    def start(component, **settings):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        log = (tmp_path / f"{component}.log").open("w+")
        logs.append(log)
        env = {
            **os.environ,
            "SPAS_COMPONENT": component,
            "EXECUTOR_LOG_DIR": str(tmp_path / "audit"),
            "AGENT_TOKEN": "agent-test",
            "DIAGNOSTIC_AGENT_TOKEN": "agent-test",
            "WORKER_AGENT_TOKEN": "agent-test",
            **settings,
        }
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "apps.mvp.service:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env=env,
            stdout=log,
            stderr=log,
        )
        processes.append(process)
        url = f"http://127.0.0.1:{port}"
        with httpx.Client(trust_env=False, timeout=0.5) as client:
            for _ in range(200):
                try:
                    if client.get(url + "/health").status_code == 200:
                        return url
                except httpx.TransportError:
                    pass
                if process.poll() is not None:
                    break
                time.sleep(0.05)
        log.seek(0)
        pytest.fail(log.read())

    try:
        executor_settings = {}
        orchestrator_settings = {}
        if getattr(request, "param", False):
            executor_settings["SPAS_EXECUTION_DB"] = str(tmp_path / "execution.sqlite3")
            orchestrator_settings["SPAS_INCIDENT_DB"] = str(tmp_path / "incidents.sqlite3")
        executor = start("executor", DIAGNOSTIC_TOKEN="diagnostic", WORKER_TOKEN="worker",
                         **executor_settings)
        diagnostic = start("diagnostic", DIAGNOSTIC_TOKEN="diagnostic", EXECUTOR_URL=executor)
        worker = start("worker", WORKER_TOKEN="worker", EXECUTOR_URL=executor, PLANNER_MODE="stub")
        orchestrator = start(
            "orchestrator", DIAGNOSTIC_URL=diagnostic + "/process", WORKER_URL=worker + "/process",
            **orchestrator_settings,
        )
        yield orchestrator, logs, executor
    finally:
        for process in reversed(processes):
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for log in logs:
            log.close()


def test_network_pipeline(deployed):
    url, logs, _ = deployed
    with httpx.Client(base_url=url, timeout=55, trust_env=False) as client:
        created = client.post("/incidents", json={})
        assert created.status_code == 201, created.text
        incident_id = created.json()["incident_id"]
        result = client.post(f"/incidents/{incident_id}/process")
        assert result.status_code == 200, result.text
        body = result.json()
        diagnostics = []
        for log in logs:
            log.seek(0)
            diagnostics.append(log.read())
        assert body["status"] == "resolved", (body, diagnostics)
        assert body["verification"]["resolved"]
        assert body["execution_results"][0]["status"] == "succeeded"
        assert body["execution_results"][0]["safety_checked"]
        assert client.post(f"/incidents/{incident_id}/process").json() == body


async def test_mcp_replay_is_blocked_over_http(deployed):
    from apps.mvp.client import ExecutorClient

    _, _, url = deployed
    client = ExecutorClient(url + "/worker/mcp", "worker")
    arguments = {
        "command": ["spas-demo", "repair", "demo-service"],
        "context": {"incident_id": "network-replay", "reason": "test"},
    }
    first = await client.call("execute_command", arguments)
    replay = await client.call("execute_command", arguments)
    assert first["status"] == "succeeded"
    assert replay["status"] == "error"
    assert replay["request_id"] and replay["request_id"] != first["request_id"]


@pytest.mark.parametrize("deployed", [True], indirect=True)
def test_durable_pipeline_over_separate_http_processes(deployed, tmp_path):
    from core.incidents.journal import Journal

    url, _, _ = deployed
    with httpx.Client(base_url=url, timeout=55, trust_env=False) as client:
        result = client.post("/incidents/detect").raise_for_status().json()["incident"]
        key = result["incident_id"]
        assert result["status"] == "resolved" and result["verification"]["resolved"]
        assert client.get(f"/incidents/{key}").json() == result
        assert client.get("/knowledge/search?symptom=stopped").json()[0]["incident_id"] == key
        audit = client.get(f"/incidents/{key}/audit").json()
        assert audit["events"][-1]["status"] == "resolved"
        diagnosis_event, = audit["diagnostic_knowledge"]
        assert diagnosis_event["evidence"]["instructions"]["source_ids"] == ["demo-service-v1"]
    receipt, = Journal(tmp_path / "execution.sqlite3").execution_audit(key)
    assert receipt["request_id"] == result["execution_results"][0]["request_id"]
