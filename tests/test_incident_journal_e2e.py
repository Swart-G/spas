"""Exercise the local user entry point across actual process exits and abrupt termination."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from apps.mvp.advisor import MAX_RESPONSE_BYTES, LocalModelAdvisor
from apps.mvp.local import local_app
from core.incidents.demo import REPAIR
from core.incidents.journal import Journal
from executer.server_mcp.Models import ExecutionContext
from shared.contracts.messages import RoleEnum

ROOT = Path(__file__).resolve().parents[1]


def child_env(path):
    return {
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "EXECUTOR_LOG_DIR": str(path / "audit"),
    }


def run(path, *args):
    result = subprocess.run(
        [sys.executable, "-m", "apps.mvp.local", "--state-dir", str(path), *args],
        cwd=ROOT,
        env=child_env(path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def diagnosis(incident):
    step = next(item for item in incident["history"] if item["stage"] == "diagnosis")
    assert step["sender"] == "diagnostic_agent"
    return step, step["output_data"]["knowledge_evidence"]


def test_restart_and_retrieve_prior_verified_repair(tmp_path):
    first_id, second_id, note_id = (str(uuid4()) for _ in range(3))
    first = run(tmp_path, "detect", "--key", first_id)["incident"]
    assert first["verification"]["resolved"] is True
    _, first_evidence = diagnosis(first)
    assert first_evidence["incidents"]["source_ids"] == []
    assert first_evidence["instructions"]["source_ids"] == ["demo-service-v1"]
    assert run(tmp_path, "show", first_id) == first
    assert run(tmp_path, "detect", "--key", first_id)["incident"] == first
    second = run(tmp_path, "detect", "--key", second_id)["incident"]
    assert second["status"] == "resolved" and second["knowledge_refs"] == [first_id]
    step, evidence = diagnosis(second)
    assert evidence["incidents"] == {
        "operation": "search_verified_incidents", "source_ids": [first_id],
        "conflicting_source_ids": [],
    }
    assert evidence["instructions"]["operation"] == "search_allowed_instructions"
    assert run(tmp_path, "audit", second_id)["diagnostic_knowledge"] == [
        {"message_id": step["message_id"], "evidence": evidence}
    ]
    assert len(run(tmp_path, "list")) == 2
    assert run(tmp_path, "similar", "healthy") == []
    assert {hit["incident_id"] for hit in run(tmp_path, "similar", "stopped")} == {
        first_id,
        second_id,
    }
    note = run(tmp_path, "note", first_id, "confirmed_recovery", "--key", note_id)
    assert run(tmp_path, "note", first_id, "confirmed_recovery", "--key", note_id) == note
    assert run(tmp_path, "search-notes", "confirmed_recovery") == [note]
    assert run(tmp_path, "runbook")["id"] == "demo-service-v1"
    assert run(tmp_path, "audit", first_id)["executor"][0]["status"] == "succeeded"


def test_diagnostic_knowledge_excludes_conflicting_history_and_eval_answers(tmp_path):
    historical = run(tmp_path, "detect")["incident"]
    historical_id = historical["incident_id"]
    answer_id = str(uuid4())
    (tmp_path / "expected_root_cause.json").write_text(json.dumps({
        "incident_id": answer_id, "root_cause": historical["root_cause"], "expected": "resolved",
    }))

    denied = run(tmp_path, "--fixture", "deny", "detect")["incident"]
    assert diagnosis(denied)[1]["incidents"]["source_ids"] == [historical_id]
    assert denied["execution_results"][0]["status"] == "denied"
    held = run(tmp_path, "--fixture", "maintenance", "detect")["incident"]
    stopped_metrics = diagnosis(historical)[0]["output_data"]["metrics"]
    held_step, evidence = diagnosis(held)
    assert held_step["output_data"]["metrics"] == stopped_metrics
    assert held["root_cause"] != historical["root_cause"]
    assert evidence["cause"] == "maintenance_hold"
    assert evidence["incidents"]["source_ids"] == []
    assert evidence["incidents"]["conflicting_source_ids"] == [historical_id]
    assert evidence["instructions"]["source_ids"] == ["demo-maintenance-hold-v1"]
    assert held["knowledge_refs"] == [] and held["execution_results"] == []
    assert held["status"] == "failed" and held["verification"]["resolved"] is False
    assert run(tmp_path, "audit", held["incident_id"])["executor"] == []
    assert run(tmp_path, "show", held["incident_id"]) == held
    assert run(tmp_path, "similar", "stopped")[0]["incident_id"] == historical_id
    assert run(tmp_path, "runbook", "demo-maintenance-hold-v1")["diagnosis"] == held["root_cause"]


def test_refusal_pre_action_retry_and_uncertainty(tmp_path):
    denied = run(tmp_path, "--fixture", "deny", "detect")["incident"]
    assert denied["status"] == "failed" and not denied["reconciliation_required"]
    assert denied["execution_results"][0]["status"] == "denied"
    review = run(tmp_path, "--advisor", "review", "detect")["incident"]
    assert review["execution_results"][0]["status"] == "approval_required"
    assert not review["reconciliation_required"]
    transient = run(tmp_path, "--fixture", "transient", "detect")["incident"]
    assert transient["status"] == "resolved" and transient["attempt"] == 2
    journal = run(tmp_path, "audit", transient["incident_id"])
    assert [row["status"] for row in journal["executor"]] == ["not_started", "succeeded"]
    assert any(event["reason"] == "fixture_not_started" for event in journal["events"])
    assert run(tmp_path, "metrics")["replans"] == 1

    lost = run(tmp_path, "--fixture", "uncertain", "detect")["incident"]
    key = lost["incident_id"]
    assert lost["status"] == "failed" and lost["reconciliation_required"]
    assert run(tmp_path, "process", key) == lost
    assert [row["status"] for row in run(tmp_path, "audit", key)["executor"]] == ["unknown"]
    blocked = run(tmp_path, "detect")["incident"]
    assert blocked["last_error"] == "awaiting_reconciliation" and not blocked["execution_results"]
    reviewed = run(tmp_path, "reconcile", key)
    assert reviewed["status"] == "failed" and not reviewed["reconciliation_required"]
    assert run(tmp_path, "detect")["incident"]["status"] == "resolved"


def test_killed_after_action_but_before_worker_reply(tmp_path):
    key = str(uuid4())
    child = """
import asyncio, sys
import httpx
from apps.mvp.local import local_app
from shared.contracts.messages import RoleEnum

async def main():
    app = local_app(sys.argv[1])
    agent = app.state.orchestrator.agents[RoleEnum.REMEDIATION]
    original = agent.process
    async def pause_before_ack(message):
        result = await original(message)
        assert result.is_success
        await asyncio.Event().wait()
        return result
    agent.process = pause_before_ack
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                    base_url="http://localhost") as client:
            await client.post("/incidents/detect", headers={"Idempotency-Key": sys.argv[2]})

asyncio.run(main())
"""
    journal = Journal(tmp_path / "incidents.sqlite3")
    with (tmp_path / "child.log").open("w+") as log:
        process = subprocess.Popen(
            [sys.executable, "-c", child, str(tmp_path), key],
            cwd=ROOT,
            env=child_env(tmp_path),
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and process.poll() is None:
                receipts = journal.execution_audit(key)
                if receipts and receipts[0]["status"] == "succeeded":
                    break
                time.sleep(0.02)
            else:
                log.seek(0)
                raise AssertionError(log.read())
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
    restored = run(tmp_path, "show", key)
    assert restored["status"] == "failed" and restored["reconciliation_required"]
    assert restored["last_error"] == "interrupted_remediation"
    assert run(tmp_path, "process", key) == restored
    (receipt,) = run(tmp_path, "audit", key)["executor"]
    assert receipt["status"] == "succeeded" and receipt["attempt"] == 1


async def test_storage_privacy_and_local_mutation_boundary(tmp_path):
    app = local_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            denied = await client.post(
                "/incidents/detect", headers={"Origin": "http://example.test"}
            )
            assert denied.status_code == 403
            marker = "synthetic-private-log-marker"
            raw = await client.post("/incidents", json={"title": marker, "description": marker})
            assert raw.status_code == 201
            key = raw.json()["incident_id"]
            note = await client.post(f"/incidents/{key}/notes", json={"observation": marker})
            assert note.status_code == 422
            result = (await client.post(f"/incidents/{key}/process")).json()
            assert result["status"] == "resolved"
            healthy = (await client.post("/incidents/detect")).json()
            assert healthy == {"observed": "running", "incident": None}
    data = (tmp_path / "incidents.sqlite3").read_bytes()
    assert marker.encode() not in data and b"Simulated service ready" not in data

    with closing(sqlite3.connect(tmp_path / "incidents.sqlite3")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1


async def test_periodic_detector_runs_pipeline_without_post(tmp_path):
    app = local_app(tmp_path, interval=1)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            async with asyncio.timeout(7):
                while True:
                    rows = (await client.get("/incidents")).json()
                    if rows and rows[0]["status"] == "resolved":
                        break
                    await asyncio.sleep(0.1)
            assert len(rows) == 1 and rows[0]["verification"]["resolved"] is True


class AdviceStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.read_count = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk


async def test_local_model_advisor_contract_is_bounded_and_contains_no_incident_data():
    seen = []

    def answer(request):
        seen.append(request)
        message = json.dumps({"decision": "REQUIRE_APPROVAL", "reason": "test"})
        body = {"choices": [{"finish_reason": "stop", "message": {"content": message}}]}
        return httpx.Response(200, stream=AdviceStream([json.dumps(body).encode()]))

    transport = httpx.MockTransport(answer)
    with pytest.raises(ValueError, match="127.0.0.1"):
        LocalModelAdvisor("http://example.test:8092", "fixture-model", transport=transport)
    advisor = LocalModelAdvisor("http://127.0.0.1:8092", "fixture-model", transport=transport)
    decision = await advisor.check(
        REPAIR,
        ExecutionContext(incident_id="synthetic-private-marker", reason="another-private-marker"),
    )
    assert decision.decision == "REQUIRE_APPROVAL" and len(seen) == 1
    assert seen[0].url.path == "/v1/chat/completions"
    assert b"private-marker" not in seen[0].content and "authorization" not in seen[0].headers


@pytest.mark.parametrize(
    ("headers", "expected_read_count", "error"),
    [
        ({"Content-Encoding": "gzip"}, 0, "Compressed"),
        ({"Content-Length": "unknown"}, 0, "Invalid Safety advice length"),
        ({"Content-Length": str(MAX_RESPONSE_BYTES + 1)}, 0, "response limit"),
        ({}, 2, "response limit"),
        ({"Content-Length": "1"}, 2, "response limit"),
    ],
)
async def test_local_model_advisor_caps_response_before_decoding(
    headers, expected_read_count, error
):
    stream = AdviceStream([b"x", b"x" * MAX_RESPONSE_BYTES])
    transport = httpx.MockTransport(lambda _: httpx.Response(200, headers=headers, stream=stream))
    advisor = LocalModelAdvisor("http://127.0.0.1:8092", "fixture-model", transport=transport)
    with pytest.raises(ValueError, match=error):
        await advisor.check(REPAIR, ExecutionContext(incident_id="fixture-only", reason="test"))
    assert stream.read_count == expected_read_count


async def test_worker_plans_with_prior_reference_and_drops_raw_proposal(tmp_path):
    prior = run(tmp_path, "detect")["incident"]["incident_id"]
    app = local_app(tmp_path)
    http_agent = app.state.orchestrator.agents[RoleEnum.REMEDIATION]
    planner = http_agent.transport.app.state.agent.planner
    original = planner.create_plan
    seen = []

    async def record_context(problem):
        seen.append(problem)
        proposal = await original(problem)
        return proposal.model_copy(update={"summary": "synthetic-private-plan-marker"})

    planner.create_plan = record_context
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://localhost") as client:
            result = (await client.post("/incidents/detect")).json()["incident"]
    assert result["status"] == "resolved" and result["knowledge_refs"] == [prior]
    assert len(seen) == 1 and prior in seen[0] and "confirm against current observations" in seen[0]
    assert result["remediation_plan"]["actions"] == [list(REPAIR)]
    assert b"synthetic-private-plan-marker" not in (tmp_path / "incidents.sqlite3").read_bytes()
