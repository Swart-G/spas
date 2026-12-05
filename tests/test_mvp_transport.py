"""Real HTTP + MCP round trip across four independently running processes."""

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
import pytest


@dataclass
class Stack:
    orchestrator: str
    logs: list
    executor: str
    pids: dict[str, int]


@contextmanager
def deployment(tmp_path, *, durable=False, generation="initial", fixture="recovery"):
    processes = []
    logs = []
    pids = {}
    log_dir = tmp_path / generation
    log_dir.mkdir()

    def start(component, **settings):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        log = (log_dir / f"{component}.log").open("w+")
        logs.append(log)
        env = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "SPAS_COMPONENT": component,
            "EXECUTOR_LOG_DIR": str(log_dir / "audit"),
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
        pids[component] = process.pid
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
        if durable:
            executor_settings["SPAS_EXECUTION_DB"] = str(tmp_path / "execution.sqlite3")
            orchestrator_settings["SPAS_INCIDENT_DB"] = str(tmp_path / "incidents.sqlite3")
        executor = start("executor", DIAGNOSTIC_TOKEN="diagnostic", WORKER_TOKEN="worker",
                         SPAS_DEMO_FIXTURE=fixture, **executor_settings)
        diagnostic = start("diagnostic", DIAGNOSTIC_TOKEN="diagnostic", EXECUTOR_URL=executor,
                           AGENT_TOKEN="diagnostic-a2a")
        worker = start("worker", WORKER_TOKEN="worker", EXECUTOR_URL=executor, PLANNER_MODE="stub",
                       AGENT_TOKEN="worker-a2a")
        orchestrator = start(
            "orchestrator", DIAGNOSTIC_URL=diagnostic + "/process", WORKER_URL=worker + "/process",
            DIAGNOSTIC_AGENT_TOKEN="diagnostic-a2a", WORKER_AGENT_TOKEN="worker-a2a",
            **orchestrator_settings,
        )
        yield Stack(orchestrator, logs, executor, pids)
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for log in logs:
            log.close()


@pytest.fixture
def deployed(tmp_path, request):
    with deployment(tmp_path, durable=getattr(request, "param", False)) as stack:
        yield stack.orchestrator, stack.logs, stack.executor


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


def trace_new_incident(client, key, executor_journal):
    headers = {"Idempotency-Key": key}
    response = client.post("/incidents/detect", headers=headers)
    incident = response.raise_for_status().json()["incident"]
    audit = client.get(f"/incidents/{key}/audit").raise_for_status().json()
    assert incident["incident_id"] == key
    assert [step["stage"] for step in incident["history"]] == [
        "triage", "diagnosis", "remediation", "verification"
    ]
    assert [event["kind"] for event in audit["events"][:2]] == ["created", "detected"]
    assert all(event["incident_id"] == key for event in audit["events"])
    for step in incident["history"]:
        matching = [event for event in audit["events"] if event["message_id"] == step["message_id"]]
        assert [event["kind"] for event in matching] == ["dispatch", "finished"]
        assert all(event["stage"] == step["stage"] for event in matching)
    _, diagnosis, _, verification = incident["history"]
    assert diagnosis["sender"] == verification["sender"] == "diagnostic_agent"
    assert diagnosis["message_id"] != verification["message_id"]
    assert audit["diagnostic_knowledge"] == [
        {"message_id": diagnosis["message_id"],
         "evidence": diagnosis["output_data"]["knowledge_evidence"]}
    ]
    receipts = executor_journal.execution_audit(key)
    assert [row["request_id"] for row in receipts] == [
        row["request_id"] for row in incident["execution_results"]
    ]
    return {"incident": incident, "orchestrator_audit": audit, "executor_receipts": receipts}


def test_knowledge_recovers_across_transport_process_restart(tmp_path):
    from core.incidents.journal import Journal

    first_id, second_id, hold_id = (str(uuid4()) for _ in range(3))
    executor_journal = Journal(tmp_path / "execution.sqlite3")
    proof = {"planner": "stub", "transport": "four loopback HTTP/MCP processes"}
    with deployment(tmp_path, durable=True, generation="before") as before:
        with httpx.Client(base_url=before.orchestrator, timeout=55, trust_env=False) as client:
            first = trace_new_incident(client, first_id, executor_journal)
            assert first["incident"]["status"] == "resolved"
            assert first["incident"]["verification"]["resolved"] is True
            assert first["incident"]["knowledge_refs"] == []
            assert first["executor_receipts"][0]["safety_checked"]
            proof["before_restart"] = {"pids": before.pids, **first}

    with deployment(tmp_path, durable=True, generation="after") as after:
        assert set(before.pids.values()).isdisjoint(after.pids.values())
        with httpx.Client(base_url=after.orchestrator, timeout=55, trust_env=False) as client:
            restored = client.get(f"/incidents/{first_id}").raise_for_status().json()
            assert restored == first["incident"]
            replay = client.post("/incidents/detect", headers={"Idempotency-Key": first_id})
            assert replay.raise_for_status().json()["incident"] == first["incident"]
            assert executor_journal.execution_audit(first_id) == first["executor_receipts"]
            second = trace_new_incident(client, second_id, executor_journal)
            assert second["incident"]["status"] == "resolved"
            assert second["incident"]["verification"]["resolved"] is True
            evidence = second["orchestrator_audit"]["diagnostic_knowledge"][0]["evidence"]
            assert evidence["incidents"]["operation"] == "search_verified_incidents"
            assert evidence["incidents"]["source_ids"] == [first_id]
            assert second["incident"]["knowledge_refs"] == [first_id]
            proof["after_restart"] = {"pids": after.pids, "prior_replay_preserved": True, **second}

    with deployment(tmp_path, durable=True, generation="hold", fixture="maintenance") as hold:
        with httpx.Client(base_url=hold.orchestrator, timeout=55, trust_env=False) as client:
            negative = trace_new_incident(client, hold_id, executor_journal)
            incident = negative["incident"]
            assert incident["root_cause"] != second["incident"]["root_cause"]
            assert incident["status"] == "failed" and incident["verification"]["resolved"] is False
            assert incident["knowledge_refs"] == [] and negative["executor_receipts"] == []
            evidence = negative["orchestrator_audit"]["diagnostic_knowledge"][0]["evidence"]
            assert set(evidence["incidents"]["conflicting_source_ids"]) == {first_id, second_id}
            assert evidence["instructions"]["source_ids"] == ["demo-maintenance-hold-v1"]
            proof["fresh_conflicting_observation"] = {"pids": hold.pids, **negative}

    evidence_dir = os.environ.get("SPAS_E2E_EVIDENCE_DIR")
    if evidence_dir:
        (Path(evidence_dir) / "transport-restart.json").write_text(
            json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
