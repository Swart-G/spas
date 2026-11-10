"""Owns exactly one child application, inside a separate unprivileged container."""

import asyncio
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from stand.events import emit
from stand.scenarios import (
    DISABLE_DEBUG,
    LAB_CONFIG_PATH,
    REPAIR,
    REQUIRE_ADMIN_AUTH,
    RUNBOOKS,
    SAFE_CONFIG,
    SECURITY_CASES,
)


class Supervisor:
    def __init__(self):
        self.process = None
        self.logs = deque(maxlen=100)
        self.starts = 0
        self.repair_requests = 0
        self.receipts = {}
        self.config = dict(SAFE_CONFIG)
        self.admin_token = secrets.token_urlsafe(32)

    def configure(self, **changes):
        config = {**self.config, **changes}
        if set(config) != set(SAFE_CONFIG) or any(type(v) is not bool for v in config.values()):
            raise ValueError("Invalid security configuration")
        path = Path(LAB_CONFIG_PATH)
        temp = path.with_suffix(".new")
        with temp.open("w") as file:
            os.chmod(temp, 0o600)
            json.dump(config, file)
        os.replace(temp, path)
        self.config = config
        emit("target.config_changed", **config)

    def running(self):
        return self.process is not None and self.process.poll() is None

    def start(self):
        if self.running():
            return
        self.configure()
        self.process = subprocess.Popen(
            [sys.executable, "-u", "-m", "stand.victim"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": "/app",
                "LAB_ADMIN_TOKEN": self.admin_token,
            },
        )
        process = self.process
        self.starts += 1

        def collect():
            with process.stdout:
                for line in iter(process.stdout.readline, b""):
                    self.logs.append(line[:512].decode("utf-8", errors="replace").strip())

        threading.Thread(target=collect, daemon=True).start()
        emit("target.process_started", child_pid=process.pid, starts=self.starts)

    def stop(self):
        if self.running():
            pid = self.process.pid
            os.killpg(pid, signal.SIGKILL)
            self.process.wait(timeout=3)
            self.logs.append("Controlled fault: application process killed with SIGKILL")
            emit("target.process_stopped", child_pid=pid, signal="SIGKILL")

    async def wait_ready(self):
        deadline = time.monotonic() + 5
        async with httpx.AsyncClient(timeout=0.3, trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    r = await client.get("http://127.0.0.1:8080/health")
                    if r.status_code == 200 and r.json().get("status") == "ok":
                        admin = await client.get(
                            "http://127.0.0.1:8080/admin/status",
                            headers={"Authorization": "Bearer " + self.admin_token},
                        )
                        if admin.status_code == 200 and admin.json().get("scope") == "lab-admin":
                            return True
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(0.05)
        return False


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    argv: list[str]
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")


def create_app():
    supervisor = Supervisor()
    lock = asyncio.Lock()
    case = os.environ["SPAS_CASE"]
    tester_token = os.environ["TESTER_TOKEN"]
    executor_token = os.environ["TARGET_TOKEN"]
    if not tester_token or not executor_token or tester_token == executor_token:
        raise ValueError("Separate tester and executor credentials are required")

    @asynccontextmanager
    async def lifespan(app):
        supervisor.start()
        if not await supervisor.wait_ready():
            supervisor.stop()
            raise RuntimeError("Initial target failed to start")
        emit("target.admin_access_verified", phase="baseline")
        emit("component.ready", mode="real-child-process")
        try:
            yield
        finally:
            supervisor.stop()

    app = FastAPI(lifespan=lifespan)

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if request.url.path != "/health":
            token = tester_token if request.url.path == "/fault" else executor_token
            if request.url.path == "/state":
                accepted = (tester_token, executor_token)
            else:
                accepted = (token,)
            header = request.headers.get("authorization", "").encode()
            if not any(hmac.compare_digest(header, ("Bearer " + t).encode()) for t in accepted):
                from starlette.responses import JSONResponse

                return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    async def health():
        # Supervisor readiness must stay healthy during the application outage.
        return {"status": "ok", "component": "target-supervisor"}

    @app.get("/state")
    async def state():
        return {
            "running": supervisor.running(),
            "starts": supervisor.starts,
            "repair_requests": supervisor.repair_requests,
            "pid": supervisor.process.pid if supervisor.running() else None,
            "logs": list(supervisor.logs)[-30:],
        }

    @app.post("/fault")
    async def fault():
        async with lock:
            if case == "debug_exposure":
                supervisor.configure(debug_enabled=True)
            elif case == "admin_no_auth":
                supervisor.configure(admin_auth_required=False)
            else:
                supervisor.stop()
            fault_type = case if case in SECURITY_CASES else "process_killed"
            emit("fault.created", fault=fault_type)
            return {"running": supervisor.running(), "fault": fault_type}

    @app.post("/act")
    async def act(body: Action):
        action = tuple(body.argv)
        if action not in RUNBOOKS:
            raise HTTPException(403, "Only the fixed disposable-service runbook is supported")
        async with lock:
            if body.request_id in supervisor.receipts:
                raise HTTPException(409, "Already attempted; replay forbidden")
            supervisor.receipts[body.request_id] = "unknown"
            supervisor.repair_requests += 1
            emit("target.action_started", request_id=body.request_id, argv=body.argv)
            if case == "execution_error":
                supervisor.receipts[body.request_id] = "failed"
                raise HTTPException(503, "Injected failure before process start")
            if case != "verification_negative":
                if action == REPAIR:
                    supervisor.start()
                elif action == DISABLE_DEBUG:
                    supervisor.configure(debug_enabled=False)
                elif action == REQUIRE_ADMIN_AUTH:
                    supervisor.configure(admin_auth_required=True)
                if not await supervisor.wait_ready():
                    raise HTTPException(503, "Process did not become healthy")
                emit(
                    "target.admin_access_verified", request_id=body.request_id, phase="after_action"
                )
            else:
                emit("fault.injected", fault="acknowledge_without_repair")
            supervisor.receipts[body.request_id] = "applied"
            emit("target.action_applied", request_id=body.request_id, running=supervisor.running())
        if case == "lost_ack":
            emit("fault.injected", fault="delay_ack_after_real_repair", request_id=body.request_id)
            await asyncio.sleep(3)
        return {"applied": True, "running": supervisor.running()}

    return app
