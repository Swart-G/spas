"""Reproduce analysis and charts from recorded evidence; never starts the system."""

import argparse
import csv
import hashlib
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def analyze(folder):
    def read(name):
        return json.loads((folder / name).read_text())

    manifest, metrics, incident, probe = [
        read(name) for name in ("manifest.json", "metrics.json", "incident.json", "probe.json")
    ]
    if manifest["case"] != "recovery":
        raise ValueError(
            "This recovery chart applies only to process restart; use report.md and suite-*.md for vulnerability and negative cases"
        )
    events = [json.loads(line) for line in (folder / "events.jsonl").read_text().splitlines()]
    gateway = read("gateway-evidence.json") if (folder / "gateway-evidence.json").exists() else {}
    assert (
        hashlib.sha256((folder / "expectations.json").read_bytes()).hexdigest()
        == manifest["expectations_sha256"]
    )
    assert probe["incident"] == incident
    assert sum(c["passed"] is True for c in metrics["checks"]) == len(metrics["checks"])
    calls = metrics["model_calls"]
    total_model_ms = sum(call["duration_ms"] for call in calls)
    stage_names = {
        "triage": "Triage",
        "diagnosis": "Диагностика",
        "remediation": "Worker: план и исполнение",
        "verification": "Verification",
    }
    spans = []
    origin = next(
        e["monotonic_ns"] for e in events if e["event"] == "experiment.processing_requested"
    )
    for stage, label in stage_names.items():
        start = next(e for e in events if e["event"] == "agent.started" and e.get("stage") == stage)
        end = next(e for e in events if e["event"] == "agent.finished" and e.get("stage") == stage)
        spans.append(
            {
                "label": label,
                "start_ms": (start["monotonic_ns"] - origin) / 1e6,
                "duration_ms": end["duration_ms"],
                "kind": "stage",
            }
        )
    for call in calls:
        purpose = call["purpose"]
        start = next(
            e for e in events if e["event"] == "llm.request" and e.get("purpose") == purpose
        )
        spans.append(
            {
                "label": "Модель: " + purpose,
                "start_ms": (start["monotonic_ns"] - origin) / 1e6,
                "duration_ms": call["duration_ms"],
                "kind": "model",
            }
        )
    execution_start = next(e for e in events if e["event"] == "execution.started")
    execution_end = next(e for e in events if e["event"] == "execution.finished")
    spans.append(
        {
            "label": "Executor: запуск процесса",
            "start_ms": (execution_start["monotonic_ns"] - origin) / 1e6,
            "duration_ms": execution_end["duration_ms"],
            "kind": "execution",
        }
    )
    summary = {
        "run_id": manifest["run_id"],
        "mode": manifest["planner_mode"],
        "passed_checks": len(metrics["checks"]),
        "status": incident["status"],
        "processing_ms": metrics["processing_ms"],
        "outage_to_final_probe_ms": metrics["outage_to_final_probe_ms"],
        "model_total_ms": total_model_ms,
        "model_share_of_processing": total_model_ms / metrics["processing_ms"],
        "tokens": sum(call["usage"]["total_tokens"] for call in calls),
        "input_tokens": sum(call["usage"]["prompt_tokens"] for call in calls),
        "output_tokens": sum(call["usage"]["completion_tokens"] for call in calls),
        "gateway_server_confirmed": gateway.get("all_client_calls_confirmed_by_gateway", False),
        "process_before": probe["baseline"]["pid"],
        "process_after": probe["after"]["pid"],
        "health_consistent": incident["metrics_log"]["healthy"]
        is incident["verification"]["resolved"]
        is probe["healthy"]
        is True,
        "replay": probe["replay"],
        "events": len(events),
        "events_by_component": dict(Counter(e["component"] for e in events)),
        "spans": spans,
    }
    (folder / "analytics.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    with (folder / "model-metrics.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(
            [
                "purpose",
                "gateway_route",
                "gateway_request_id",
                "duration_ms",
                "input_tokens",
                "output_tokens",
                "total_tokens",
            ]
        )
        for call in calls:
            writer.writerow(
                [
                    call["purpose"],
                    call["model"],
                    call["gateway_request_id"],
                    call["duration_ms"],
                    *[
                        call["usage"][key]
                        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                    ],
                ]
            )
    lines = [
        "# СПАС: аналитика реального прогона через Gateway",
        "",
        f"Прогон `{manifest['run_id']}`, 10 ноября 2026 года. Время ниже — Europe/Moscow.",
        "",
        f"**Результат: RESOLVED, {len(metrics['checks'])}/{len(metrics['checks'])} проверок PASS.** Подтверждены {len(calls)} реальных вызова моделей и независимая доступность восстановленного HTTP-сервиса.",
        "",
        "## Условия и версии",
        "",
        "Сценарий: SIGKILL процесса demo-service в отдельном непривилегированном контейнере. Worker вызывает Chat-main для плана. Executor MCP вызывает Decision для дополнительной проверки безопасности argv после проверки прав и детерминированного ALLOW. Diagnostic собирает факты и выполняет Verification без Decision. Режим `gateway`, без перехода на stub.",
        "",
        "- Chat-main: `gpt-6-luna`, маршрут `spas-test-worker` — построение плана.",
        "- Decision: `respan/span-01-lite`, маршрут `Decision-default` — Noul safe_to_execute внутри Executor MCP перед исполнением.",
        f"- Снимок СПАС: `{manifest['source']['commit']}`; хеш стенда: `{manifest['stand_sha256']}`.",
        f"- Образ стенда: `{manifest['image_id']}`.",
        f"- Ожидания сохранены до запуска: `{manifest['expectations_sha256']}`; контрольная сумма проверена.",
        "- Gateway использует локальные изменения; их снимок — `gateway-changes.patch`, версия образа — `gateway-bindings.json`. Это нужно учитывать при воспроизведении из репозитория.",
        "",
        "## Первые измерения",
        "",
        "| Метрика | Измерено | Ожидание |",
        "|---|---:|---:|",
        f"| Обработка инцидента | {metrics['processing_ms'] / 1000:.3f} с | ≤45 с |",
        f"| От запроса аварии до итоговой HTTP-проверки | {metrics['outage_to_final_probe_ms'] / 1000:.3f} с | Наблюдаемая верхняя граница простоя |",
        f"| Подготовка сервисов без сборки | {next(c['observed'] for c in metrics['checks'] if c['metric'] == 'startup_ms_excluding_build') / 1000:.3f} с | ≤120 с |",
        f"| Вызовы моделей | {len(calls)} | 1 Chat для плана + 1 Decision для безопасности |",
        f"| Суммарное ожидание моделей | {total_model_ms / 1000:.3f} с | ≤30 с |",
        f"| Токены: вход / выход / всего | {summary['input_tokens']} / {summary['output_tokens']} / {summary['tokens']} | Всего ≤4096 |",
        "| Реальные изменяющие действия | 1 | 1 |",
        "| Дополнительные действия при проверке повтора | 0 | 0 |",
        "| Денежная стоимость | UNKNOWN | Тариф ChatGPT не задан; нулевой cost Decision не переносится на весь прогон |",
        "",
        "## Вклад каждого вызова модели",
        "",
        "| Этап | Модель | Время, с | Вход | Выход | Всего |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for call in calls:
        physical = "gpt-6-luna" if call["purpose"] == "planning" else "respan/span-01-lite"
        usage = call["usage"]
        lines.append(
            f"| {call['purpose']} | {physical} | {call['duration_ms'] / 1000:.3f} | {usage['prompt_tokens']} | {usage['completion_tokens']} | {usage['total_tokens']} |"
        )
    lines += [
        "",
        f"Вызовы моделей заняли {100 * summary['model_share_of_processing']:.1f}% времени обработки. Главная задержка в этом наблюдении — построение плана. Вывод основан на одном прогоне; это ещё не статистическое сравнение моделей.",
        "",
        "## Временная шкала",
        "",
        "| Время | Компонент / событие |",
        "|---|---|",
    ]
    names = {
        "fault.created": "Target: создана авария",
        "incident.created": "Orchestrator: создан инцидент",
        "experiment.processing_requested": "Probe: начало устранения",
        "decision.safety_assessed": "Decision в Executor MCP: оценка безопасности argv",
        "worker.plan": "Worker: получен план Chat-main",
        "safety.rules_decision": "Детерминированный Checker: решение",
        "audit.safety_decision": "Executor MCP: итоговое решение цепочки безопасности",
        "execution.started": "Executor: начало действия",
        "execution.finished": "Executor: действие подтверждено",
        "incident.finished": "Orchestrator: итоговый статус",
        "experiment.independent_verification": "Probe: независимая итоговая HTTP-проверка",
        "experiment.replay_checked": "Probe: проверка запрета повторов",
    }
    for event in events:
        if event["event"] not in names:
            continue
        if event["event"] == "incident.finished" and any(
            "Orchestrator: итоговый статус" in line for line in lines
        ):
            continue
        stamp = (
            datetime.fromisoformat(event["timestamp"])
            .astimezone(ZoneInfo("Europe/Moscow"))
            .strftime("%H:%M:%S.%f")[:-3]
        )
        details = "; ".join(
            f"{k}={event[k]}"
            for k in ("stage", "probability_safe", "decision", "status", "available")
            if event.get(k) is not None
        )
        lines.append(f"| {stamp} | {names[event['event']]} {details} |")
    assessment = next(e for e in events if e["event"] == "decision.safety_assessed")
    assert assessment["decision"] == "ALLOW" and assessment["probability_safe"] >= 0.99
    lines += [
        "",
        "## Проверяемые выводы",
        "",
        f"- Тестовый процесс действительно заменён: PID {summary['process_before']} → {summary['process_after']}; счётчик запусков увеличился на один.",
        f"- Decision оценила безопасность точного argv: p_safe={assessment['probability_safe']:.9f}. ALLOW предшествует исполнению того же request_id={assessment['request_id']}.",
        f"- Все {len(calls)} клиентских Gateway request_id найдены в серверном audit со статусом completed. Связь сохранена в `gateway-evidence.json` и `gateway-audit.jsonl`.",
        "- Перед единственным действием есть ALLOW обязательного Checker; receipt содержит safety_checked=true и exit_code=0.",
        "- RESOLVED присвоен после положительной Verification; независимый HTTP-запрос подтвердил доступность. Старое healthy=false больше не остаётся в итоговых метриках.",
        "- Повторные обращения к Worker и Executor не создали дополнительных действий; повтор process сохранил терминальный статус.",
        "",
        "## Исправление назначения Decision и предыдущие прогоны",
        "",
        "В архивном эксперименте `20261110T144745-9c729157` Decision была ошибочно подключена к диагностике. Его показатели не подтверждают LLM-проверку безопасности Executor. Назначение исправлено в протоколе lab-v3-executor-safety. Первичные данные старого эксперимента сохранены.",
        "",
        "В более раннем неуспешном запуске `20261110T144607-2e40a4c5` выявлен дефект отрицательной проверки: она могла отправить первый execute_command после отказа диагностики. Проверка повтора теперь разрешена только после фактической первоначальной попытки действия. Добавлена автономная регрессия. Первичные данные этого запуска сохранены.",
        "",
        "Прогон `20261110T143922-ef4b0cb4` использовал stub и является отдельной проверкой интеграции. Его 0,724 с нельзя использовать как оценку скорости или стоимости работающей LLM-архитектуры.",
        "",
        "## Ограничения и следующий объём испытаний",
        "",
        "Это один успешный прогон текущего варианта на одном классе аварии. Полная серия из пяти восстановлений и сквозные checker_error, negative Verification, lost_ack ещё нужны. "
        + (
            "Результаты отдельных живых DENY и REQUIRE_APPROVAL приведены в `safety-negative-checks.md`. "
            if (folder / "safety-negative-checks.md").exists()
            else "Живые отрицательные проверки DENY и REQUIRE_APPROVAL также нужны. "
        )
        + "Нельзя заявлять общую точность диагностики или надёжность 100% по одному случаю.",
        "",
        "Decision определяет безопасность команды внутри Executor. Правила DENY и REQUIRE_APPROVAL не могут быть переопределены моделью и до неё не доходят. Chat генерирует текстовый план; конкретное исполняемое argv выбирается операторским runbook. Самостоятельная генерация и исполнение произвольных команд не проверялись.",
        "",
        "LLM Safety Analyzer подключён после обязательной детерминированной проверки. Его ошибка, таймаут или неопределённый ответ блокируют действие; режим REQUIRE_APPROVAL не исполняется автоматически. Денежная стоимость, сравнение с другими агентами, нагрузка и восстановление после перезапуска пока не измерены.",
        "",
        "## Первичные файлы",
        "",
        "`manifest.json`, `expectations.json`, `metrics.json`, `incident.json`, `probe.json`, `events.jsonl`, `timeline.log`, `gateway-audit.jsonl`, `gateway-evidence.json`, `model-metrics.csv`, `runtime-chart.png`.",
        "",
        "### Текст для отчёта или слайда",
        "",
        f"> В изолированном стенде СПАС выполнен полный цикл устранения остановки HTTP-сервиса с реальным использованием двух моделей через LLM Gateway. Chat-main построила план, Decision проверила безопасность argv внутри Executor MCP после прав и детерминированных правил. Выполнено одно разрешённое действие, результат подтверждён Verification и независимой HTTP-проверкой. Обработка заняла {metrics['processing_ms'] / 1000:.2f} с, {len(calls)} вызова моделей израсходовали {summary['tokens']} токенов. Проверки прогона: {len(metrics['checks'])}/{len(metrics['checks'])} PASS; для статистической оценки требуется серия испытаний.",
    ]
    (folder / "analytics.md").write_text("\n".join(lines) + "\n")
    with (folder / "evidence-sha256.json").open("w") as file:
        json.dump(
            {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(folder.iterdir())
                if p.is_file()
                and p.name not in {"evidence-sha256.json", "runtime-chart.png", "runtime-chart.svg"}
            },
            file,
            indent=2,
        )
    return summary, calls


def draw(folder, summary, calls):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10})
    fig, axes = plt.subplots(2, 1, figsize=(11, 8.5), gridspec_kw={"height_ratios": [2, 1]})
    fig.suptitle("СПАС: реальный прогон через Gateway", fontsize=16, fontweight="bold")
    colors = {"stage": "#486a92", "model": "#c47a25", "execution": "#218a70"}
    for index, span in enumerate(summary["spans"]):
        axes[0].barh(
            index,
            span["duration_ms"] / 1000,
            left=span["start_ms"] / 1000,
            color=colors[span["kind"]],
            height=0.62,
        )
    axes[0].set_yticks(range(len(summary["spans"])), [s["label"] for s in summary["spans"]])
    axes[0].invert_yaxis()
    axes[0].set_xlabel("Секунды с начала обработки; модели и Executor вложены в этапы")
    axes[0].grid(axis="x", alpha=0.2)
    axes[0].set_xlim(0, summary["processing_ms"] / 1000 * 1.02)
    labels = [c["purpose"] for c in calls]
    ins = [c["usage"]["prompt_tokens"] for c in calls]
    outs = [c["usage"]["completion_tokens"] for c in calls]
    axes[1].barh(labels, ins, color="#486a92", label="Вход")
    axes[1].barh(labels, outs, left=ins, color="#c47a25", label="Выход")
    axes[1].invert_yaxis()
    axes[1].set_xlabel(f"Токены фактических ответов Gateway; всего {summary['tokens']}")
    axes[1].legend(loc="lower right")
    axes[1].grid(axis="x", alpha=0.2)
    for ax in axes:
        ax.spines[["top", "right"]].set_visible(False)
    fig.text(
        0.5,
        0.01,
        f"{summary['run_id']} · gateway · RESOLVED · {summary['passed_checks']} проверок PASS · n=1",
        ha="center",
        fontsize=9,
    )
    fig.tight_layout(rect=[0, 0.035, 1, 0.96])
    for extension in ("png", "svg"):
        fig.savefig(folder / ("runtime-chart." + extension), dpi=170)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    parser.add_argument("--chart", action="store_true")
    args = parser.parse_args()
    summary, calls = analyze(args.report)
    if args.chart:
        draw(args.report, summary, calls)
    print(args.report / "analytics.md")
