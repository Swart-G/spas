"""Run the SQLite-backed isolated SPAS pipeline locally or through its loopback API."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import httpx2

from agents.http import HttpAgent
from agents.worker.planner import StubPlanner
from apps.mvp.agents import DiagnosticAgent, TriageAgent, WorkerAgent
from apps.mvp.client import ExecutorClient
from apps.mvp.executor import configured_executor
from apps.mvp.public import create_public_app
from apps.mvp.service import create_agent_app
from core.incidents.journal import Journal
from core.incidents.knowledge import ALLOWED_INSTRUCTIONS
from shared.contracts.messages import RoleEnum

OBSERVATIONS = ("confirmed_outage", "confirmed_recovery", "follow_up_needed", "false_alarm")
FIXTURES = ("recovery", "deny", "transient", "uncertain", "maintenance")


def local_app(
    state_dir,
    fixture="recovery",
    advisor="disabled",
    *,
    interval=0.0,
    stability_seconds=0.0,
    advisor_url=None,
    advisor_model=None,
):
    state_dir = Path(state_dir).resolve()
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.environ.setdefault("EXECUTOR_LOG_DIR", str(state_dir / "logs"))
    journal = Journal(state_dir / "incidents.sqlite3")
    diagnostic_key, worker_key, a2a_key = (token_urlsafe(24) for _ in range(3))
    executor = configured_executor(
        diagnostic_key,
        worker_key,
        journal=journal,
        fixture=fixture,
        advisor=advisor,
        advisor_url=advisor_url,
        advisor_model=advisor_model,
    )
    diagnostic = DiagnosticAgent(
        ExecutorClient(
            "http://executor/diagnostic/mcp",
            diagnostic_key,
            transport=httpx2.ASGITransport(app=executor),
        ),
        stability_seconds=stability_seconds,
    )
    worker = WorkerAgent(
        StubPlanner(),
        ExecutorClient(
            "http://executor/worker/mcp", worker_key, transport=httpx2.ASGITransport(app=executor)
        ),
    )
    agents = {RoleEnum.TRIAGE: TriageAgent()}
    for role, name, agent in (
        (RoleEnum.DIAGNOSTIC, "diagnostic", diagnostic),
        (RoleEnum.REMEDIATION, "worker", worker),
    ):
        app = create_agent_app(name, agent, a2a_key)
        agents[role] = HttpAgent(
            role, f"http://{name}/process", token=a2a_key, transport=httpx.ASGITransport(app=app)
        )
    public = create_public_app(agents, journal=journal, executor=executor, interval=interval)
    public.state.simulator = executor.state.resource
    return public


def loopback_origin(value):
    url = urlsplit(value)
    if (
        url.scheme != "http"
        or url.hostname not in {"localhost", "127.0.0.1"}
        or url.username is not None
        or url.password is not None
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise argparse.ArgumentTypeError("Expected a local HTTP origin on 127.0.0.1 or localhost")
    return value.rstrip("/")


def request(args):
    prefix = f"/incidents/{getattr(args, 'id', '')}"
    paths = {
        "detect": ("POST", "/incidents/detect"),
        "create": ("POST", "/incidents"),
        "list": ("GET", "/incidents"),
        "show": ("GET", prefix),
        "process": ("POST", prefix + "/process"),
        "audit": ("GET", prefix + "/audit"),
        "note": ("POST", prefix + "/notes"),
        "notes": ("GET", prefix + "/notes"),
        "search-notes": ("GET", "/knowledge/notes"),
        "reconcile": ("POST", prefix + "/reconcile"),
        "similar": ("GET", "/knowledge/search"),
        "metrics": ("GET", "/incident-metrics"),
        "runbook": ("GET", f"/knowledge/runbooks/{getattr(args, 'instruction', '')}"),
    }
    method, path = paths[args.command]
    options = {}
    if getattr(args, "key", None):
        options["headers"] = {"Idempotency-Key": str(args.key)}
    if args.command == "create":
        options["json"] = {}
    if args.command == "similar":
        options["params"] = {"symptom": args.symptom}
    if args.command == "note":
        options["json"] = {"observation": args.observation}
    if args.command == "search-notes":
        options["params"] = {"observation": args.observation}
    return method, path, options


async def execute(args):
    method, path, options = request(args)
    if args.url:
        async with httpx.AsyncClient(base_url=args.url, trust_env=False, timeout=300) as client:
            return await client.request(method, path, **options)
    app = local_app(
        args.state_dir,
        args.fixture,
        args.advisor,
        advisor_url=args.advisor_url,
        advisor_model=args.advisor_model,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost", trust_env=False
        ) as client:
            return await client.request(method, path, **options)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path(".spas"))
    parser.add_argument("--fixture", choices=FIXTURES, default="recovery")
    parser.add_argument(
        "--advisor", choices=("disabled", "review", "local-model"), default="disabled"
    )
    parser.add_argument("--advisor-url")
    parser.add_argument("--advisor-model")
    parser.add_argument("--url", type=loopback_origin)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("create", "detect"):
        commands.add_parser(command).add_argument("--key", type=UUID)
    for command in ("show", "process", "audit", "notes", "reconcile"):
        commands.add_parser(command).add_argument("id", type=UUID)
    for command in ("list", "metrics"):
        commands.add_parser(command)
    commands.add_parser("runbook").add_argument(
        "instruction", nargs="?", default="demo-service-v1",
        choices=[item.id for item in ALLOWED_INSTRUCTIONS],
    )
    commands.add_parser("similar").add_argument("symptom", choices=("stopped", "healthy"))
    commands.add_parser("search-notes").add_argument("observation", choices=OBSERVATIONS)
    note = commands.add_parser("note")
    note.add_argument("id", type=UUID)
    note.add_argument("observation", choices=OBSERVATIONS)
    note.add_argument("--key", type=UUID)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8010)
    serve.add_argument("--poll-seconds", type=float, default=0)
    args = parser.parse_args(argv)
    if args.command == "serve":
        import uvicorn

        uvicorn.run(
            local_app(
                args.state_dir,
                args.fixture,
                args.advisor,
                interval=args.poll_seconds,
                advisor_url=args.advisor_url,
                advisor_model=args.advisor_model,
            ),
            host="127.0.0.1",
            port=args.port,
            workers=1,
        )
        return 0
    try:
        response = asyncio.run(execute(args))
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))
        return 0 if response.is_success else 1
    except (httpx.HTTPError, RuntimeError, OSError, ValueError) as exc:
        print(f"SPAS request failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
