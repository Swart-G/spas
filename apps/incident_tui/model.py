"""Project journal responses onto fields safe for terminal display."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

STAGES = {
    "triage": "Triage",
    "diagnosis": "Diagnostic",
    "remediation": "Worker",
    "verification": "Verification",
}
ROLE_NAMES = {
    "orchestrator": "Orchestrator",
    "triage_agent": "Triage",
    "diagnostic_agent": "Diagnostic",
    "remediation_agent": "Worker",
}
STAGE_ROLES = {
    "triage": "Triage",
    "diagnosis": "Diagnostic",
    "remediation": "Worker",
    "verification": "Diagnostic",
}
STATUS = {
    "new": ("○", "Новый"),
    "investigating": ("›", "Диагностика"),
    "remediating": ("›", "Исправление"),
    "verifying": ("›", "Проверка"),
    "resolved": ("✓", "Подтверждён"),
    "failed": ("×", "Сбой"),
}
REASONS = {
    "fixture_not_started": "Исполнение не началось",
    "execution_unconfirmed": "Исполнение не подтверждено",
    "interrupted_remediation": "Исправление прервано",
    "interrupted_read": "Чтение прервано",
    "operator_reviewed_running": "Сервис работает",
    "operator_reviewed_stopped": "Сервис остановлен",
    "awaiting_reconciliation": "Другой случай ждёт сверки",
    "stage_failed": "Ошибка этапа",
}
EVENTS = {
    "created": "Инцидент открыт",
    "detected": "Диагностика обнаружила сбой",
    "dispatch": "Отправка",
    "finished": "Этап завершён",
    "replan": "Повтор диагностики",
    "blocked": "Переход заблокирован",
    "interrupted": "Этап прерван",
    "reconciled": "Оператор провёл сверку",
}
RECEIPTS = {
    "succeeded": ("✓", "Выполнено"),
    "failed": ("×", "Ошибка исполнения"),
    "denied": ("×", "Отказ Safety"),
    "approval_required": ("!", "Требуется одобрение"),
    "timeout": ("×", "Тайм-аут"),
    "timed_out": ("×", "Тайм-аут"),
    "error": ("×", "Ошибка Executor"),
    "unknown": ("?", "Итог неизвестен"),
    "not_started": ("↺", "Не началось"),
}
INSTRUCTIONS = frozenset({"demo-service-v1", "demo-maintenance-hold-v1"})
ACTIVE = frozenset({"new", "investigating", "remediating", "verifying"})


class SchemaError(ValueError):
    """The endpoint did not return the expected response shape."""


def code(value, choices, default=""):
    return value if isinstance(value, str) and value in choices else default


def identifier(value):
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        canonical = str(UUID(value))
    except ValueError:
        return None
    return canonical if canonical == value.lower() else None


def timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def attempt(value):
    return value if type(value) is int and value in (1, 2) else None


def records(value, *, limit):
    if isinstance(value, list):
        return [item for item in value[:limit] if isinstance(item, dict)]
    return []


def ids(value, *, limit, validate=identifier):
    if isinstance(value, list):
        return tuple(dict.fromkeys(item for raw in value[:limit] if (item := validate(raw))))
    return ()


@dataclass(frozen=True)
class Incident:
    id: str
    caption: str
    status: str
    next_stage: str
    attempt: int | None
    needs_review: bool
    error: str

    @property
    def badge(self):
        if self.needs_review:
            return "!", "Ждёт сверки"
        if self.error == "awaiting_reconciliation":
            return "!", "Блокировка"
        return STATUS.get(self.status, ("?", "Статус неизвестен"))


def incident(raw):
    if not isinstance(raw, dict) or not (incident_id := identifier(raw.get("incident_id"))):
        return None
    return Incident(
        id=incident_id,
        caption="demo-service" if raw.get("title") == "Demo service unavailable" else "Инцидент",
        status=code(raw.get("status"), STATUS),
        next_stage=code(raw.get("next_stage"), STAGES),
        attempt=attempt(raw.get("attempt")),
        needs_review=raw.get("reconciliation_required") is True,
        error=code(raw.get("last_error"), REASONS),
    )


def incident_list(raw):
    if not isinstance(raw, list):
        raise SchemaError
    parsed = {}
    for entry in raw[:100]:
        if item := incident(entry):
            parsed.setdefault(item.id, item)
    if raw and not parsed:
        raise SchemaError
    return tuple(parsed.values())


@dataclass(frozen=True)
class Result:
    stage: str
    source: str
    consumer: str
    at: datetime | None
    success: bool
    evidence: dict | None


def results(raw, incident_id):
    parsed = {}
    for row in records(raw.get("history"), limit=100):
        if identifier(row.get("incident_id")) != incident_id:
            continue
        message = identifier(row.get("message_id"))
        stage = code(row.get("stage"), STAGES)
        source = ROLE_NAMES.get(code(row.get("sender"), ROLE_NAMES))
        consumer = ROLE_NAMES.get(code(row.get("receiver"), ROLE_NAMES))
        success = row.get("is_success")
        if not message or not stage or not source or not consumer or type(success) is not bool:
            continue
        output = row.get("output_data")
        output = output if isinstance(output, dict) else {}
        evidence = output.get("knowledge_evidence")
        parsed[message] = Result(
            stage,
            source,
            consumer,
            timestamp(row.get("timestamp")),
            success and (stage != "verification" or output.get("resolved") is True),
            evidence if stage == "diagnosis" and success and isinstance(evidence, dict) else None,
        )
    return parsed


@dataclass(frozen=True)
class Activity:
    key: tuple[str, int | str]
    at: datetime | None
    kind: str
    label: str
    stage: str = ""
    attempt: int | None = None
    message: str | None = None
    edge: tuple[str, str] | None = None
    inferred: bool = False
    mark: str = "·"
    reason: str = ""
    elapsed: timedelta | None = None


def duration(start, end):
    return end - start if start and end and end >= start else None


def journal_events(raw, incident_id, history):
    entries = {}
    for row in records(raw, limit=100):
        seq = row.get("seq")
        kind = code(row.get("kind"), EVENTS)
        if (
            identifier(row.get("incident_id")) == incident_id
            and type(seq) is int
            and seq > 0
            and kind
        ):
            entries[seq] = row
    events, dispatched, matched = [], {}, set()
    for seq, row in sorted(entries.items()):
        kind = row["kind"]
        at = timestamp(row.get("at"))
        stage = code(row.get("stage"), STAGES)
        message = identifier(row.get("message_id"))
        result = history.get(message)
        completion = kind in {"finished", "replan"}
        label, edge, inferred, mark = EVENTS[kind], None, False, "·"
        if kind == "dispatch" and stage:
            edge, inferred, mark = ("Orchestrator", STAGE_ROLES[stage]), True, "›"
            if message:
                dispatched[message, stage] = at
        if completion:
            mark = "×" if row.get("status") == "failed" else "○"
            if result and result.stage == stage:
                matched.add(message)
                edge = result.source, result.consumer
                mark = "✓" if result.success else "×"
                label = "Результат агента" if kind == "finished" else label
        mark = {"replan": "↺", "blocked": "!", "interrupted": "!"}.get(kind, mark)
        events.append(
            Activity(
                ("journal", seq),
                at,
                kind,
                label,
                stage,
                attempt(row.get("attempt")),
                message,
                edge,
                inferred,
                mark,
                REASONS.get(code(row.get("reason"), REASONS), ""),
                duration(dispatched.get((message, stage)), at) if completion else None,
            )
        )
    for message, result in history.items():
        if message not in matched:
            events.append(
                Activity(
                    ("history", message),
                    result.at,
                    "result",
                    "Результат из истории",
                    result.stage,
                    message=message,
                    edge=(result.source, result.consumer),
                    mark="✓" if result.success else "×",
                )
            )
    return events


def executor_events(raw, incident_id):
    events = []
    for row in records(raw, limit=2):
        request_id = identifier(row.get("request_id"))
        current_attempt = attempt(row.get("attempt"))
        if (
            identifier(row.get("incident_id")) != incident_id
            or not request_id
            or not current_attempt
        ):
            continue
        started = timestamp(row.get("started_at"))
        finished = timestamp(row.get("finished_at"))
        if started:
            events.append(
                Activity(
                    ("execution_start", request_id),
                    started,
                    "execution_start",
                    "Запрос к Executor",
                    "executor",
                    current_attempt,
                    request_id,
                    ("Worker", "Safety/Executor"),
                    True,
                    "›",
                )
            )
        if finished:
            mark, label = RECEIPTS.get(code(row.get("status"), RECEIPTS), RECEIPTS["unknown"])
            checked = row.get("safety_checked")
            reason = (
                "Ответ Safety записан"
                if checked == 1 and type(checked) in (bool, int)
                else "Ответ Safety не подтверждён"
            )
            events.append(
                Activity(
                    ("execution_end", request_id),
                    finished,
                    "execution_end",
                    label,
                    "executor",
                    current_attempt,
                    request_id,
                    mark=mark,
                    reason=reason,
                    elapsed=duration(started, finished),
                )
            )
    return events


@dataclass(frozen=True)
class Source:
    kind: str
    id: str
    message: str | None


def sources(raw, history, audit):
    collected = {}
    evidence_by_message = {
        message: result.evidence for message, result in history.items() if result.evidence
    }
    for entry in records(audit.get("diagnostic_knowledge"), limit=100):
        message = identifier(entry.get("message_id"))
        evidence = entry.get("evidence")
        if message and isinstance(evidence, dict):
            evidence_by_message.setdefault(message, evidence)
    for message, evidence in evidence_by_message.items():
        incidents = evidence.get("incidents")
        if (
            isinstance(incidents, dict)
            and incidents.get("operation") == "search_verified_incidents"
        ):
            for key, kind in (("source_ids", "case"), ("conflicting_source_ids", "conflict")):
                for source_id in ids(incidents.get(key), limit=3):
                    collected[kind, source_id] = Source(kind, source_id, message)
        instructions = evidence.get("instructions")
        if (
            isinstance(instructions, dict)
            and instructions.get("operation") == "search_allowed_instructions"
        ):
            for source_id in ids(
                instructions.get("source_ids"), limit=2, validate=lambda x: code(x, INSTRUCTIONS)
            ):
                collected["instruction", source_id] = Source("instruction", source_id, message)
    for source_id in ids(raw.get("knowledge_refs"), limit=3):
        collected.setdefault(("case", source_id), Source("case", source_id, None))
    return tuple(collected.values())


@dataclass(frozen=True)
class Detail:
    incident: Incident
    activity: tuple[Activity, ...]
    sources: tuple[Source, ...]
    has_audit: bool

    @property
    def active_event(self):
        if self.incident.status not in ACTIVE:
            return None
        checkpoints = (
            event
            for event in self.activity
            if event.key[0] == "journal"
            and event.kind in {"dispatch", "finished", "replan", "interrupted", "blocked"}
        )
        latest = max(checkpoints, key=lambda event: event.key[1], default=None)
        return latest if latest and latest.kind == "dispatch" else None


def incident_detail(raw, audit, expected_id):
    item = incident(raw)
    if item is None or item.id != expected_id:
        raise SchemaError
    history = results(raw, item.id)
    has_audit = (
        isinstance(audit, dict)
        and isinstance(audit.get("events"), list)
        and isinstance(audit.get("executor"), list)
    )
    audit = audit if has_audit else {}
    events = journal_events(audit.get("events"), item.id, history)
    events.extend(executor_events(audit.get("executor"), item.id))
    events.sort(
        key=lambda event: (
            event.at is not None,
            event.at,
            event.key[1] if event.key[0] == "journal" else 0,
        )
    )
    return Detail(item, tuple(events), sources(raw, history, audit), has_audit)
