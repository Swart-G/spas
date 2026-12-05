"""Transfers derived from typed incident records, and their presentation clock."""

from collections import deque
from dataclasses import dataclass, field

from .model import Activity, identifier

# Verification has its own card, although the message is addressed to Diagnostic.
ROUTES = {
    "diagnosis": ("Orchestrator", "Diagnostic"),
    "remediation": ("Orchestrator", "Worker"),
    "verification": ("Orchestrator", "Diagnostic"),
    "executor": ("Worker", "Safety/Executor"),
}
TRAVEL_SECONDS = 1.05


@dataclass(frozen=True)
class Transfer:
    stage: str
    returning: bool
    event: Activity
    id: str

    @property
    def key(self):
        # The same result can move from history into a matching audit checkpoint.
        return self.stage, self.returning, self.id

    @property
    def route(self):
        pair = ROUTES[self.stage]
        return pair[::-1] if self.returning else pair


def transfers(activity):
    projected = {}
    for event in activity:
        pair = ROUTES.get(event.stage)
        event_id = identifier(event.message)
        if not pair or not event_id or event.edge not in (pair, pair[::-1]):
            continue
        if event.inferred:
            if event.kind not in {"dispatch", "execution_start"}:
                continue
        elif event.kind not in {"dispatch", "finished", "replan", "result"}:
            continue
        transfer = Transfer(event.stage, event.edge == pair[::-1], event, event_id)
        projected[transfer.key] = transfer
    return tuple(projected.values())


@dataclass
class Playback:
    motion: bool = True
    recorded: tuple[Transfer, ...] = ()
    _seen: set[tuple[str, bool, str]] = field(default_factory=set)
    _pending: deque[Transfer] = field(default_factory=deque)
    _current: Transfer | None = None
    _started: float | None = None
    _paused: float | None = None
    _baseline: bool = False
    _repeat_count: int | None = None

    def observe(self, routes):
        self.recorded = tuple(route for route in routes if not route.event.inferred)
        fresh = [route for route in self.recorded if route.key not in self._seen]
        self._seen.update(route.key for route in fresh)
        if self._baseline and self.motion and self._repeat_count is None:
            self._pending.extend(fresh)
        self._baseline = True

    def live(self):
        self._pending.clear()
        self._current = self._started = self._paused = self._repeat_count = None

    def reset(self):
        self.live()
        self.recorded = ()
        self._seen.clear()
        self._baseline = False

    def replay(self):
        self.live()
        self._pending.extend(self.recorded)
        self._repeat_count = len(self._pending)
        if not self.motion:
            self._paused = 0.0

    def toggle_pause(self, tick):
        if not self.motion:
            return
        if self._paused is None:
            self._paused = tick
        else:
            if self._started is not None:
                self._started += tick - self._paused
            self._paused = None

    def step(self, tick):
        if self._repeat_count is None:
            self.replay()
        if self._pending:
            self._current = self._pending.popleft()
        self._started = None
        self._paused = tick

    def frame(self, tick):
        if self.motion and self._paused is None:
            if self._started is None or tick - self._started >= TRAVEL_SECONDS:
                self._started = None
                if self._pending:
                    self._current = self._pending.popleft()
                    self._started = tick
                elif self._repeat_count is None:
                    self._current = None
        if self._started is None:
            return self._current, None
        display_time = self._paused if self._paused is not None else tick
        return self._current, min(1.0, max(0.0, (display_time - self._started) / TRAVEL_SECONDS))

    @property
    def caption(self):
        if self._repeat_count is not None:
            position = self._repeat_count - len(self._pending)
            if self._repeat_count == 0:
                return "Повтор · записей нет"
            base = f"Повтор {position}/{self._repeat_count}"
        else:
            base = "Эфир"
        if not self.motion:
            return f"{base} · без анимации"
        return f"{base} · пауза" if self._paused is not None else base
