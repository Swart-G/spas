"""MCP-сервер: команда, Safety Checker, argv без shell, результат."""

import argparse
import asyncio
import hashlib
import json
import logging
import time
import uuid
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp_types import CallToolResult, TextContent
from pydantic import Field

from executer.safety_checker.permissions import AgentRole, permits_command

from .Models import Command, DiagnosticResult, ExecutionContext, ExecutionResult, ServiceName
from .Runner import run_command
from .Configuration import load_checker
from .Execution_policy import validate_read_paths
from .Diagnostics import diagnose_service
from .Safety_contract import SafetyCheckerPort, SafetyDecision
from .Logging import REQUEST_CONTEXT, setup_logging, shutdown_logging

logger = logging.getLogger("executor.server")
SAFETY_CHECK_TIMEOUT_SECONDS = 5.0


def tool_result(result: ExecutionResult | DiagnosticResult) -> CallToolResult:
    """Единый формат обычного ответа и отказа при занятом сервере."""
    data = result.model_dump(mode="json")
    return CallToolResult(
        structured_content=data,
        content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
        is_error=result.status != "succeeded",
    )


class ExecutorMCPServer(MCPServer):
    """Журналируем вызов до валидации SDK, в том числе отклонённые аргументы."""

    def __init__(self, *args, agent_role=AgentRole.DIAGNOSTIC, **kwargs):
        super().__init__(*args, **kwargs)
        self._agent_role = agent_role
        self._request_lock = asyncio.Lock()

    async def call_tool(self, name, arguments, context=None):
        request_id = uuid.uuid4().hex
        token = REQUEST_CONTEXT.set({"request_id": request_id, "agent_role": self._agent_role.value})
        started = time.monotonic()
        status = "error"
        exit_code = None
        safety_checked = False
        # Имя неизвестного инструмента тоже может содержать пользовательские данные.
        known_tools = {"execute_command", "get_service_logs", "get_service_state", "check_service_availability"}
        logger.info("request_received", extra={"tool": name if name in known_tools else "unknown"})
        try:
            allowed = {
                "execute_command": {"command", "context"},
                "get_service_logs": {"service", "context", "lines"},
                "get_service_state": {"service", "context"},
                "check_service_availability": {"service", "context"},
            }
            if name in allowed and (
                not isinstance(arguments, dict) or set(arguments) - allowed[name]
            ):
                raise ToolError("Unexpected tool arguments")
            # Весь цикл, включая async checker, имеет один слот без очереди.
            # Между locked() и acquire нет await, допускающего второй вход.
            if self._request_lock.locked():
                logger.warning("request_busy")
                diagnostic_kinds = {
                    "get_service_logs": "logs", "get_service_state": "state",
                    "check_service_availability": "availability",
                }
                if name in diagnostic_kinds:
                    result = tool_result(DiagnosticResult(
                        status="error", kind=diagnostic_kinds[name],
                        service="unknown", request_id=request_id,
                        error="Executor is busy; retry after the current request finishes",
                    ))
                else:
                    result = tool_result(ExecutionResult(
                        status="error", error="Executor is busy; retry after the current request finishes",
                        request_id=request_id,
                    ))
            else:
                async with self._request_lock:
                    result = await super().call_tool(name, arguments, context)
            data = result.structured_content or {}
            status = data.get("status", "error")
            exit_code = data.get("exit_code")
            safety_checked = data.get("safety_checked", False)
            return result
        except asyncio.CancelledError:
            status = "cancelled"
            logger.warning("request_cancelled")
            raise
        except UnexpectedToolError:
            logger.error("request_failed", exc_info=True)
            raise ToolError(f"Executor request failed; request_id={request_id}") from None
        except ToolError:
            status = "rejected"
            logger.warning("request_rejected", exc_info=True)
            # SDK/Pydantic может включать весь отвергнутый ввод в текст ошибки.
            # Не возвращаем его в контекст модели или ручной stderr-журнал.
            raise ToolError(
                f"Invalid tool or arguments; request_id={request_id}"
            ) from None
        except Exception:
            logger.error("request_failed", exc_info=True)
            raise ToolError(f"Executor request failed; request_id={request_id}") from None
        finally:
            safety_checked = (REQUEST_CONTEXT.get() or {}).get("safety_checked", safety_checked)
            level = logging.INFO if status == "succeeded" else logging.ERROR if status == "error" else logging.WARNING
            logger.log(level, "request_finished", extra={
                "status": status, "exit_code": exit_code,
                "safety_checked": safety_checked,
                "duration_ms": round((time.monotonic() - started) * 1000, 1),
            })
            REQUEST_CONTEXT.reset(token)


def create_server(
    checker: SafetyCheckerPort | None = None,
    *,
    allow_unchecked: bool = False,
    agent_role: AgentRole = AgentRole.DIAGNOSTIC,
    runner=None,
    diagnostic_provider=None,
    execution_ledger: dict | None = None,
    durable_ledger=None,
) -> MCPServer:
    """Создаёт MCP Executor с заданным режимом безопасности."""
    if not isinstance(agent_role, AgentRole):
        raise ValueError("Role must be assigned by the application")
    if allow_unchecked and agent_role is not AgentRole.WORKER:
        raise ValueError("Unchecked mode requires explicit Worker role")
    async def execute(argv, *, request_id):
        return await (runner or run_command)(argv, request_id=request_id)
    diagnose = diagnostic_provider if diagnostic_provider is not None else diagnose_service
    setup_logging()
    if checker is not None and allow_unchecked:
        logger.error("server_configuration_invalid")
        raise ValueError("Choose either a connected Safety Checker or manual execution without one")

    mode = "unchecked" if allow_unchecked else "blocked" if checker is None else "checked"
    logger.log(logging.INFO if mode == "checked" else logging.WARNING,
               "server_initialized", extra={"mode": mode})
    server = ExecutorMCPServer("Executor MCP", agent_role=agent_role)

    @server.tool()
    async def execute_command(
        command: Command,
        context: ExecutionContext,
    ) -> Annotated[CallToolResult, ExecutionResult]:
        """Execute literal argv in the restricted container. No shell operators or expansions."""
        request = dict(REQUEST_CONTEXT.get() or {})
        request_id = request["request_id"]
        # incident_id — произвольная строка от клиента. В журнал попадает
        # стабильная ссылка, а не её содержимое, которое может быть секретом.
        request["incident_ref"] = hashlib.sha256(context.incident_id.encode()).hexdigest()[:16]
        REQUEST_CONTEXT.set(request)
        logger.info("command_validated", extra={"command_length": sum(map(len, command)) + len(command) - 1})
        argv = tuple(command)
        if durable_ledger is not None:
            if not durable_ledger.reserve(context.incident_id, context.attempt, request_id):
                logger.warning("execution_replay_or_capacity_rejected")
                return tool_result(ExecutionResult(status="error", request_id=request_id,
                                                    error="No durable execution reservation"))
        elif execution_ledger is not None:
            # Inside the validated/audited tool and before the first await.
            # Cancelled calls retain an unknown outcome and cannot be replayed.
            if context.incident_id in execution_ledger or len(execution_ledger) >= 10000:
                logger.warning("execution_replay_or_capacity_rejected")
                return tool_result(ExecutionResult(
                    status="error", request_id=request_id,
                    error=("Incident already attempted or execution ledger is full; "
                           "no automatic replay"),
                ))
            execution_ledger[context.incident_id] = "unknown"
        safety_checked = False
        try:
            if not permits_command(agent_role, argv):
                logger.warning("agent_access_denied")
                result = ExecutionResult(status="denied", error="Operation is not permitted for this agent role")
            elif allow_unchecked:
                logger.warning("safety_bypassed")
                result = await execute(argv, request_id=request_id)
            elif checker is None:
                logger.error("safety_checker_missing")
                result = ExecutionResult(status="error", error="Safety Checker is not connected; command was not started")
            else:
                logger.info("safety_check_started")
                try:
                    async with asyncio.timeout(SAFETY_CHECK_TIMEOUT_SECONDS):
                        raw_decision = await checker.check(list(argv), context)
                    decision = SafetyDecision.model_validate(raw_decision)
                except TimeoutError:
                    logger.error("safety_check_timeout", exc_info=True)
                    result = ExecutionResult(status="error", error="Safety Checker timed out; command was not started")
                except Exception:
                    logger.error("safety_check_failed", exc_info=True)
                    result = ExecutionResult(status="error", error="Safety Checker unavailable or invalid response; command was not started")
                else:
                    safety_checked = True
                    request["safety_checked"] = True
                    REQUEST_CONTEXT.set(dict(request))
                    logger.info("safety_decision", extra={"decision": decision.decision})
                    if decision.decision == "ALLOW":
                        # Snapshot не зависит от изменений списка внутри checker.
                        try:
                            validate_read_paths(argv)
                        except (OSError, ValueError):
                            logger.warning("read_scope_rejected", exc_info=True)
                            result = ExecutionResult(status="denied", error="Read path is outside the mounted scope, is a symlink or unsupported file type")
                        else:
                            result = await execute(argv, request_id=request_id)
                    else:
                        result = ExecutionResult(
                            status="denied" if decision.decision == "DENY" else "approval_required",
                            error=decision.reason,
                        )
        except Exception:
            logger.error("internal_error", exc_info=True)
            result = ExecutionResult(status="error", error="Internal Executor error")

        result = result.model_copy(update={"request_id": request_id, "safety_checked": safety_checked})
        if durable_ledger is not None:
            durable_ledger.finish(context.incident_id, context.attempt, request_id, result)
        elif execution_ledger is not None:
            execution_ledger[context.incident_id] = result.model_dump(mode="json")
        return tool_result(result)

    def diagnostic_tool(kind: str, service: str, context: ExecutionContext, lines: int = 100) -> CallToolResult:
        request = dict(REQUEST_CONTEXT.get() or {})
        request["incident_ref"] = hashlib.sha256(context.incident_id.encode()).hexdigest()[:16]
        REQUEST_CONTEXT.set(request)
        result = diagnose(kind, service, lines=lines)
        return tool_result(result.model_copy(update={"request_id": request["request_id"]}))

    @server.tool()
    async def get_service_logs(
        service: ServiceName,
        context: ExecutionContext,
        lines: Annotated[int, Field(strict=True, ge=1, le=200)] = 100,
    ) -> Annotated[CallToolResult, DiagnosticResult]:
        """Read recent bounded logs for an operator-allowlisted service snapshot."""
        return diagnostic_tool("logs", service, context, lines)

    @server.tool()
    async def get_service_state(
        service: ServiceName,
        context: ExecutionContext,
    ) -> Annotated[CallToolResult, DiagnosticResult]:
        """Read running/stopped/paused/restarting/unknown from a fresh operator snapshot."""
        return diagnostic_tool("state", service, context)

    @server.tool()
    async def check_service_availability(
        service: ServiceName,
        context: ExecutionContext,
    ) -> Annotated[CallToolResult, DiagnosticResult]:
        """Read availability based on container state and health from a fresh snapshot.

        Stopped, paused and restarting containers are unavailable even if health is healthy.
        """
        return diagnostic_tool("availability", service, context)

    return server


def configured_server(*, allow_unchecked: bool = False, agent_role: AgentRole = AgentRole.DIAGNOSTIC) -> MCPServer:
    """Единая сборка зависимостей для stdio и ручной консоли."""
    return create_server(
        checker=None if allow_unchecked else load_checker(),
        allow_unchecked=allow_unchecked,
        agent_role=agent_role,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Restricted Linux argv executor over MCP stdio")
    parser.add_argument("--without-safety", action="store_true",
                        help="Skip Safety Checker for isolated development; Docker restrictions remain")
    parser.add_argument("--agent-role", choices=[role.value for role in AgentRole], default="diagnostic")
    args = parser.parse_args()
    setup_logging()
    status = "stopped"
    try:
        server = configured_server(allow_unchecked=args.without_safety, agent_role=AgentRole(args.agent_role))
        logger.info("server_started", extra={"transport": "stdio"})
        server.run(transport="stdio")
    except KeyboardInterrupt:
        status = "interrupted"
    except Exception:
        status = "error"
        logger.error("server_failed", exc_info=True)
        raise SystemExit(1) from None
    finally:
        logger.info("server_stopped", extra={"status": status})
        shutdown_logging()


if __name__ == "__main__":
    main()
