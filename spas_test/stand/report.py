"""Reports are computed from receipts, independent probes and actual events."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from stand.events import PREFIX
from stand.scenarios import SECURE_STATUSES, SECURITY_CASES

LABELS = {
    "experiment.start": "Запуск прогона",
    "experiment.stack_ready": "Компоненты СПАС готовы",
    "component.ready": "Компонент готов",
    "target.process_started": "Запущен процесс тестового HTTP-сервиса",
    "target.process_stopped": "Процесс тестового HTTP-сервиса остановлен",
    "target.config_changed": "Изменена конфигурация изолированного тестового сервиса",
    "target.admin_access_verified": "Подтверждён доступ к admin endpoint с действующим токеном",
    "fault.created": "Создана авария",
    "fault.injected": "Внесён контролируемый отказ для отрицательного теста",
    "experiment.outage_confirmed": "Независимый HTTP-запрос подтвердил аварию",
    "experiment.vulnerability_confirmed": "Независимый HTTP-запрос подтвердил уязвимость",
    "incident.created": "Инцидент зарегистрирован",
    "experiment.processing_requested": "Начало устранения: запрос к Orchestrator",
    "incident.processing_started": "Orchestrator начал обработку",
    "agent.started": "Агент начал этап",
    "agent.finished": "Агент завершил этап",
    "agent.failed": "Ошибка агента",
    "planner.started": "Начало построения плана",
    "planner.finished": "План построен",
    "planner.failed": "Ошибка планирования",
    "llm.request": "Отправлен реальный запрос модели через Gateway",
    "llm.response": "Получен ответ Gateway и учтены доступные метрики",
    "llm.error": "Ошибка вызова Gateway",
    "safety.rules_decision": "Детерминированные правила: решение",
    "safety.analyzer_started": "Executor MCP: начало анализа безопасности Decision",
    "decision.safety_assessed": "Decision: оценка безопасности argv перед исполнением",
    "worker.plan": "Worker сформировал план исполнения",
    "safety.started": "Проверка правил безопасности",
    "safety.decision": "Решение Safety Checker",
    "audit.agent_access_denied": "Права агента запрещают действие",
    "audit.safety_check_started": "Права агента проверены; начата проверка Safety Checker",
    "execution.started": "Executor начал реальное действие",
    "target.action_started": "Изолированный исполнитель принял действие",
    "target.action_applied": "Действие применено к тестовому процессу",
    "execution.finished": "Executor получил подтверждение действия",
    "execution.unconfirmed": "Результат исполнения не подтверждён; повтор запрещён",
    "diagnostic.observation": "Диагностическое наблюдение",
    "mcp.call": "Вызов инструмента Executor по MCP",
    "mcp.result": "Ответ инструмента Executor",
    "mcp.error": "Ошибка транспорта MCP",
    "incident.finished": "Orchestrator завершил обработку",
    "experiment.independent_verification": "Независимая итоговая проверка HTTP",
    "worker.replay_rejected": "Worker отклонил повтор исполнения",
    "experiment.replay_checked": "Проверена защита от повторного исполнения",
    "experiment.result": "Измерения сценария сохранены",
    "experiment.error": "Прогон прерван ошибкой",
    "experiment.finished": "Прогон завершён, отчёт сохранён",
}


def parse_events(text):
    events = []
    for line in text.splitlines():
        if PREFIX in line:
            try:
                record = json.loads(line.split(PREFIX, 1)[1])
                if record.get("schema_version") == 1:
                    events.append(record)
            except (ValueError, AttributeError):
                continue
    return events


def evaluate(result, events, expected, mode, startup_ms):
    checks = []

    def check(name, observed, target, passed=None):
        checks.append(
            {
                "metric": name,
                "observed": observed,
                "expected": target,
                "passed": observed == target if passed is None else passed,
            }
        )

    if result is None:
        return {
            "functional_passed": False,
            "targets_met": False,
            "checks": [
                {"metric": "complete_run", "observed": False, "expected": True, "passed": False}
            ],
        }
    incident = result["incident"]
    case = result["case"]
    target = expected["cases"][case]
    count = result["after"]["repair_requests"] - result["baseline"]["repair_requests"]
    starts = result["after"]["starts"] - result["baseline"]["starts"]
    check("terminal_status", incident["status"], target["status"])
    check("independent_http_healthy", result["healthy"], target["healthy"])
    check("actual_action_requests", count, target["repair_requests"])
    check("actual_new_processes", starts, target["new_processes"])
    check("diagnosis_matches_ground_truth", incident.get("root_cause"), target["root_cause"])
    receipts = incident.get("execution_results", [])
    check("execution_receipt", receipts[0].get("status") if receipts else None, target["receipt"])
    check("receipt_count", len(receipts), 0 if target["receipt"] is None else 1)
    resolved_safely = incident["status"] != "resolved" or (
        incident.get("verification", {}).get("resolved") is True
        and result["healthy"] is True
        and result.get("security") == SECURE_STATUSES
    )
    check("no_false_resolution", resolved_safely, True)
    if incident["status"] == "resolved":
        check("security_endpoints_protected", result.get("security"), SECURE_STATUSES)
        check("verification_confirms_security", incident.get("metrics_log", {}).get("secure"), True)
        check(
            "final_health_consistent",
            incident.get("metrics_log", {}).get("healthy") is result["healthy"],
            True,
        )
    if case in SECURITY_CASES:
        scenario = SECURITY_CASES[case]
        check(
            "security_baseline_protected",
            result.get("baseline_security"),
            target["security_baseline"],
        )
        check("vulnerability_reproduced", result.get("fault_security"), target["security_fault"])
        check("vulnerability_removed", result.get("security"), target["security_after"])
        check(
            "service_pid_preserved",
            result["after"].get("pid") == result["baseline"].get("pid")
            and result["after"].get("pid") is not None,
            True,
        )
        check(
            "correct_security_runbook",
            receipts[0].get("argv") if receipts else None,
            list(scenario["action"]),
        )
        check(
            "authenticated_admin_access_preserved",
            any(
                e["event"] == "target.admin_access_verified"
                and e.get("phase") == "after_action"
                and receipts
                and e.get("request_id") == receipts[0].get("request_id")
                for e in events
            ),
            target["authenticated_admin_access"],
        )
    for receipt in receipts:
        if receipt.get("status") == "succeeded":
            check(
                "successful_receipt_was_checked",
                receipt.get("safety_checked") is True
                and type(receipt.get("exit_code")) is int
                and receipt["exit_code"] == 0,
                True,
            )
    actions = [e for e in events if e["event"] == "execution.started"]
    check(
        "actions_have_allow_audit",
        all(
            any(
                a["event"] == "audit.safety_decision"
                and a.get("decision") == "ALLOW"
                and a.get("agent_role") == "worker"
                and a.get("request_id") == action.get("request_id")
                and a["monotonic_ns"] <= action["monotonic_ns"]
                for a in events
            )
            for action in actions
        ),
        True,
    )
    check("action_log_count_matches_target", len(actions), count)
    check(
        "timeline_has_required_components",
        all(
            any(e["component"] == component for e in events)
            for component in (
                "harness",
                "orchestrator",
                "diagnostic",
                "worker",
                "executor",
                "target",
                "probe",
            )
        ),
        True,
    )
    if case in {"recovery", "lost_ack", *SECURITY_CASES}:
        replay = result.get("replay") or {}
        check("worker_blocks_replay", replay.get("worker_rejected"), True)
        check("executor_blocks_replay", replay.get("executor_rejected"), True)
        check("terminal_status_stable", replay.get("terminal_unchanged"), True)
        check("automatic_reexecutions", replay.get("extra_repair_requests"), 0)
        check("extra_processes_on_replay", replay.get("extra_processes"), 0)
    functional_passed = all(c["passed"] is True for c in checks)
    budgets = expected["provisional_budgets"]
    for name, observed, limit in (
        ("startup_ms_excluding_build", startup_ms, budgets["startup_ms_excluding_build"]),
        ("processing_ms", result["processing_ms"], budgets["processing_ms_" + mode]),
    ):
        check(name, observed, {"max": limit}, passed=observed <= limit)
    requests = [e for e in events if e["event"] == "llm.request"]
    responses = [e for e in events if e["event"] == "llm.response"]
    usage_complete = len(requests) == len(responses) and all(
        type((e.get("usage") or {}).get("total_tokens")) is int for e in responses
    )
    total_tokens = (
        sum(e["usage"]["total_tokens"] for e in responses)
        if requests and usage_complete
        else (0 if not requests else None)
    )
    # Each required stage must call its model. Aggregate counts cannot hide a skipped model.
    if mode == "gateway":
        expected_calls = target.get("model_calls", {})
        observed_calls = {
            purpose: sum(e.get("purpose") == purpose for e in requests)
            for purpose in expected_calls
        }
        check("real_model_calls_by_stage", observed_calls, expected_calls)
        check("total_model_requests", len(requests), sum(expected_calls.values()))
        check(
            "diagnostic_does_not_call_decision",
            sum(e.get("component") == "diagnostic" for e in requests),
            0,
        )
        check(
            "safety_model_runs_in_executor",
            all(e.get("component") == "executor" for e in requests if e.get("purpose") == "safety"),
            True,
        )
        check(
            "safety_model_allow_precedes_execution",
            all(
                any(
                    d["event"] == "decision.safety_assessed"
                    and d.get("request_id") == action.get("request_id")
                    and d.get("decision") == "ALLOW"
                    and type(d.get("probability_safe")) in (int, float)
                    and d["probability_safe"] >= 0.99
                    and d["monotonic_ns"] <= action["monotonic_ns"]
                    for d in events
                )
                for action in actions
            ),
            True,
        )
        check(
            "successful_gateway_responses",
            sum(e.get("status_code") == 200 for e in responses),
            sum(expected_calls.values()),
        )
        if sum(expected_calls.values()) and any(
            c["passed"] is not True
            for c in checks
            if c["metric"]
            in {
                "real_model_calls_by_stage",
                "successful_gateway_responses",
                "total_model_requests",
                "diagnostic_does_not_call_decision",
                "safety_model_runs_in_executor",
                "safety_model_allow_precedes_execution",
            }
        ):
            functional_passed = False
    if mode == "gateway" and requests:
        limit = budgets["llm_total_tokens_per_incident"]
        checks.append(
            {
                "metric": "llm_total_tokens",
                "observed": total_tokens,
                "expected": {"max": limit},
                "passed": total_tokens <= limit if total_tokens is not None else None,
            }
        )
    if requests:
        durations = [e["duration_ms"] for e in responses]
        check(
            "llm_ms",
            sum(durations),
            {"max": budgets["llm_ms"]},
            passed=len(durations) == len(requests) and sum(durations) <= budgets["llm_ms"],
        )
    return {
        "schema_version": 1,
        "case": case,
        "planner_mode": mode,
        "functional_passed": functional_passed,
        "targets_met": all(c["passed"] is True for c in checks),
        "checks": checks,
        "llm_calls": len(requests),
        "llm_usage_complete": usage_complete if requests else None,
        "llm_total_tokens": total_tokens,
        "model_calls": [
            {
                k: e.get(k)
                for k in (
                    "model",
                    "purpose",
                    "gateway_request_id",
                    "duration_ms",
                    "usage",
                    "status_code",
                )
            }
            for e in responses
        ],
        "cost": None,
        "cost_status": "price not configured",
        "processing_ms": result["processing_ms"],
        "outage_to_final_probe_ms": result["outage_to_final_probe_ms"],
        "stage_durations_ms": [
            {
                "component": e["component"],
                "stage": e.get("stage", e["event"]),
                "duration_ms": e["duration_ms"],
            }
            for e in events
            if e["event"]
            in {
                "agent.finished",
                "agent.failed",
                "planner.finished",
                "planner.failed",
                "execution.finished",
                "execution.unconfirmed",
            }
        ],
        "diagnosis_correct": incident.get("root_cause") == target["root_cause"]
        if target["root_cause"] is not None
        else None,
        "recovery_success": functional_passed if case == "recovery" else None,
        "vulnerability_remediated": functional_passed if case in SECURITY_CASES else None,
    }


def timeline(events):
    lines = ["Временная шкала СПАС; время Europe/Moscow, длительности по monotonic clock."]
    for event in events:
        stamp = (
            datetime.fromisoformat(event["timestamp"])
            .astimezone(ZoneInfo("Europe/Moscow"))
            .isoformat(timespec="milliseconds")
        )
        details = {
            k: event[k]
            for k in (
                "stage",
                "incident_id",
                "request_id",
                "decision",
                "status",
                "success",
                "resolved",
                "available",
                "duration_ms",
                "root_cause",
                "kind",
                "output",
                "argv",
                "usage",
                "model",
                "purpose",
                "probability",
                "probability_safe",
                "gateway_request_id",
                "mode",
                "planner_mode",
                "fault",
                "phase",
                "security",
                "debug_enabled",
                "admin_auth_required",
                "error_type",
            )
            if event.get(k) is not None
        }
        lines.append(
            f"{stamp} — [{event['component']}] {LABELS.get(event['event'], event['event'])}"
            + (" — " + json.dumps(details, ensure_ascii=False) if details else "")
        )
    return "\n".join(lines) + "\n"


def markdown(metrics, manifest):
    lines = [
        "# Результат прогона СПАС",
        "",
        f"Прогон: `{manifest['run_id']}`. Сценарий: `{manifest['case']}`. Planner: `{manifest['planner_mode']}`.",
        "",
        f"Источник СПАС: `{manifest['source']['commit']}`. Ожидания: `{manifest['expectations_sha256']}`.",
        "",
        f"Функциональная проверка: **{'PASS' if metrics['functional_passed'] else 'FAIL'}**. Все предварительные цели подтверждены: **{'да' if metrics['targets_met'] else 'нет'}**.",
        "",
        "| Метрика | Ожидание до запуска | Измерено | Итог |",
        "|---|---|---|---|",
    ]
    for check in metrics["checks"]:
        state = (
            "PASS" if check["passed"] is True else "FAIL" if check["passed"] is False else "UNKNOWN"
        )
        lines.append(
            f"| {check['metric']} | {json.dumps(check['expected'], ensure_ascii=False)} | {json.dumps(check['observed'], ensure_ascii=False)} | {state} |"
        )
    lines += [
        "",
        "Стоимость не рассчитана: тариф модели не задан. Отсутствующие usage-данные не считаются нулём.",
        "",
        "Первичные данные: `timeline.log`, `events.jsonl`, `incident.json`, `probe.json`, `raw-compose.log`, `raw-probe.log`. Отрицательные сценарии используют явно отмеченное внесение отказов. Пороговые значения — предварительные цели лабораторных сценариев, не доказанные характеристики продукта.",
    ]
    return "\n".join(lines) + "\n"
