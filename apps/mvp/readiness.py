"""One fixed transition for the owned, loopback-only process used by the HTTP stand."""
from core.incidents.demo import REPAIR, SERVICE, UNREADY_LOG
from executer.server_mcp.Models import ExecutionResult


class ReadinessRecovery:
    """Mixin for the HTTP fixture. Never addresses an arbitrary PID, host or path."""

    def diagnose(self, kind, service, *, lines=100):
        result = super().diagnose(kind, service, lines=lines)
        if service == SERVICE and kind == "logs" and result.status == "succeeded":
            _, response, alive = self.trace[-1]
            if alive and response == [503, self.expected()[1]]:
                return result.model_copy(update={"output": UNREADY_LOG})
        return result

    async def execute(self, argv, *, request_id):
        if self.proc is None:
            return await super().execute(argv, request_id=request_id)
        if argv != REPAIR or self.actions != 0 or self.proc.poll() is not None:
            return ExecutionResult(status="denied", error="Replacement not allowed")
        # Never replace a live service solely on the basis of an old log.
        state = self.diagnose("state", SERVICE)
        logs = self.diagnose("logs", SERVICE)
        ready = self.diagnose("availability", SERVICE)
        if (state.output, logs.output, ready.output) != ("running", UNREADY_LOG, "unavailable"):
            return ExecutionResult(status="denied", error="Readiness evidence changed")
        if not all(alive and response == [503, self.expected()[1]]
                   for _, response, alive in self.trace[-3:]):
            return ExecutionResult(status="denied", error="Inconsistent instance identity")
        # A fresh process has its own readiness latch. Preserve the old latch as evidence.
        # External dependencies are not modified; a persistent outage must fail verification.
        self.stop()
        self.flag = self.flag.with_name("replacement-readiness")
        return await super().execute(argv, request_id=request_id)
