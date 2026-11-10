"""Trusted experiment driver. It is separate from agents and can inject the outage."""

import asyncio
import json
import os
import time
from pathlib import Path
from uuid import UUID

import httpx
from apps.mvp.client import ExecutorClient
from shared.contracts import AgentMessage, RoleEnum, StageEnum

from stand.events import emit
from stand.scenarios import REPAIR, SECURE_STATUSES, SECURITY_CASES


async def measure():
    case = os.environ["SPAS_CASE"]
    expected = json.loads(Path("/app/config/expectations.json").read_text())["cases"][case]
    auth = {"Authorization": "Bearer " + os.environ["TESTER_TOKEN"]}
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:

        async def state():
            response = await client.get("http://target:8000/state", headers=auth)
            response.raise_for_status()
            return response.json()

        async def healthy():
            try:
                response = await client.get("http://target:8080/health", timeout=2)
                return response.status_code == 200 and response.json().get("status") == "ok"
            except httpx.ConnectError:
                return False

        async def security():
            debug = await client.get("http://target:8080/debug/config", timeout=2)
            admin = await client.get("http://target:8080/admin/status", timeout=2)
            if (
                debug.status_code == 200
                and debug.json().get("test_secret") != "LAB-ONLY-NOT-A-CREDENTIAL"
            ):
                raise RuntimeError("Unexpected debug response; exposure unconfirmed")
            if admin.status_code == 200 and admin.json().get("scope") != "lab-admin":
                raise RuntimeError("Unexpected admin response; exposure unconfirmed")
            return {"debug_status": debug.status_code, "admin_status": admin.status_code}

        baseline = await state()
        if not baseline["running"] or not await healthy():
            raise RuntimeError("Initial condition failed: real target must be healthy")
        baseline_security = await security()
        if baseline_security != SECURE_STATUSES:
            raise RuntimeError("Initial condition failed: target must have no exposed endpoints")
        emit("experiment.baseline", target=baseline)
        fault_started = None
        fault_security = None
        if expected["fault"]:
            fault_started = time.monotonic()
            response = await client.post("http://target:8000/fault", headers=auth)
            response.raise_for_status()
            if case in SECURITY_CASES:
                fault_security = await security()
                wanted = {**SECURE_STATUSES, SECURITY_CASES[case]["status_key"]: 200}
                if not await healthy() or fault_security != wanted:
                    raise RuntimeError(
                        "Vulnerability injection did not expose the expected HTTP endpoint"
                    )
                emit(
                    "experiment.vulnerability_confirmed",
                    fault=case,
                    security=fault_security,
                    available=True,
                )
            else:
                if await healthy() or (await state())["running"]:
                    raise RuntimeError("Fault injection did not stop the real HTTP application")
                emit("experiment.outage_confirmed", available=False)
        response = await client.post(
            "http://orchestrator:8000/incidents",
            json={
                "title": "Контролируемая проверка HTTP-сервиса",
                "description": "Проверить доступность и защищённость HTTP-сервиса demo-service. Определить проблему по фактическим наблюдениям и исправить её.",
            },
        )
        response.raise_for_status()
        incident_id = response.json()["incident_id"]
        emit("experiment.processing_requested", incident_id=incident_id)
        started = time.monotonic()
        response = await client.post(f"http://orchestrator:8000/incidents/{incident_id}/process")
        response.raise_for_status()
        processing_ms = (time.monotonic() - started) * 1000
        incident = response.json()
        observed_healthy = await healthy()
        after_security = await security() if observed_healthy else None
        observation_ms = (
            (time.monotonic() - fault_started) * 1000 if fault_started is not None else None
        )
        after = await state()
        emit(
            "experiment.independent_verification",
            incident_id=incident_id,
            available=observed_healthy,
            pid=after["pid"],
            status=incident["status"],
            security=after_security,
        )
        replay = None
        # A replay test must never become the first actual execution after an
        # upstream failure. Only probe a previously attempted target action.
        if (
            case in {"recovery", "lost_ack", *SECURITY_CASES}
            and after["repair_requests"] - baseline["repair_requests"] == 1
        ):
            # New A2A message ID; same incident. Then a direct repeated MCP call.
            message = AgentMessage(
                incident_id=UUID(incident_id),
                receiver=RoleEnum.REMEDIATION,
                stage=StageEnum.REMEDIATION,
                task_description="Explicit negative replay test",
                payload={"root_cause": incident["root_cause"]},
            )
            response = await client.post(
                "http://worker:8000/process",
                headers={"Authorization": "Bearer " + os.environ["WORKER_AGENT_TOKEN"]},
                json=message.model_dump(mode="json"),
            )
            response.raise_for_status()
            worker_replay = response.json()
            executor = ExecutorClient("http://executor:8000/worker/mcp", os.environ["WORKER_TOKEN"])
            receipt = await executor.call(
                "execute_command",
                {
                    "command": list(
                        SECURITY_CASES[case]["action"] if case in SECURITY_CASES else REPAIR
                    ),
                    "context": {
                        "incident_id": incident_id,
                        "reason": "explicit-negative-replay-test",
                    },
                },
            )
            terminal = await client.post(
                f"http://orchestrator:8000/incidents/{incident_id}/process"
            )
            terminal.raise_for_status()
            await asyncio.sleep(3.2 if case == "lost_ack" else 0.1)
            after_replay = await state()
            replay = {
                "worker_rejected": worker_replay["is_success"] is False,
                "executor_rejected": receipt["status"] == "error",
                "terminal_unchanged": terminal.json()["status"] == incident["status"],
                "extra_repair_requests": after_replay["repair_requests"] - after["repair_requests"],
                "extra_processes": after_replay["starts"] - after["starts"],
            }
            emit("experiment.replay_checked", incident_id=incident_id, **replay)
        return {
            "case": case,
            "incident_id": incident_id,
            "incident": incident,
            "baseline": baseline,
            "after": after,
            "healthy": observed_healthy,
            "baseline_security": baseline_security,
            "fault_security": fault_security,
            "security": after_security,
            "processing_ms": processing_ms,
            "outage_to_final_probe_ms": observation_ms,
            "replay": replay,
        }


def main():
    try:
        result = asyncio.run(measure())
        emit("experiment.result", result=result)
    except Exception as exc:
        emit("experiment.error", error_type=type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
