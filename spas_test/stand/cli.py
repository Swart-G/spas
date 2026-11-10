"""Local control only. init/check never start containers or call a model."""

import argparse
import ast
import fcntl
import hashlib
import json
import math
import os
import secrets
import statistics
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from stand.events import emit
from stand.report import evaluate, markdown, parse_events, timeline

ROOT = Path(__file__).resolve().parent.parent
TOKENS = (
    "TESTER_TOKEN",
    "TARGET_TOKEN",
    "DIAGNOSTIC_TOKEN",
    "WORKER_TOKEN",
    "DIAGNOSTIC_AGENT_TOKEN",
    "WORKER_AGENT_TOKEN",
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_hash():
    paths = sorted(
        [
            *ROOT.glob("stand/*.py"),
            ROOT / "Dockerfile",
            ROOT / "compose.yaml",
            ROOT / "config/expectations.json",
            ROOT / "SOURCE.json",
            ROOT / "vendor.manifest.json",
            ROOT / "standctl",
            ROOT / "pyproject.toml",
        ]
    )
    return hashlib.sha256(
        "\n".join(f"{p.relative_to(ROOT)}:{digest(p)}" for p in paths).encode()
    ).hexdigest()


def configuration():
    path = ROOT / ".env"
    if not path.exists():
        raise ValueError("Сначала выполните ./standctl init")
    values = {}
    for line in path.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    if any(len(values.get(key, "")) < 24 for key in TOKENS) or len(
        {values[key] for key in TOKENS}
    ) != len(TOKENS):
        raise ValueError("Нужны шесть различных лабораторных токенов длиной от 24 символов")
    return values


def compose(env):
    # Explicit file and project name: unrelated Compose projects are never stopped.
    cmd = [
        "docker",
        "compose",
        "--project-name",
        "spas-test",
        "--env-file",
        str(ROOT / ".env"),
        "-f",
        str(ROOT / "compose.yaml"),
    ]
    if (ROOT / "config/gateway.local.yaml").exists():
        cmd += ["-f", str(ROOT / "config/gateway.local.yaml")]
    return cmd


def command(args, env, timeout=180):
    try:
        return subprocess.run(
            args,
            cwd=ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(
            args, 124, output + "\nCommand timeout; completion unconfirmed\n"
        )


def check_configuration(values):
    expected = json.loads((ROOT / "config/expectations.json").read_text())
    if expected["schema_version"] != 1 or expected["qualification"]["recovery_repetitions"] < 5:
        raise ValueError("Invalid expectations configuration")
    for path in ROOT.glob("stand/*.py"):
        ast.parse(path.read_text(), filename=str(path))
    manifest = json.loads((ROOT / "vendor.manifest.json").read_text())
    if any(
        not (ROOT / "vendor/spas" / name).is_file() or digest(ROOT / "vendor/spas" / name) != value
        for name, value in manifest.items()
    ):
        raise ValueError("Vendored source differs from its recorded snapshot")
    env = {**os.environ, **values}
    result = command(compose(env) + ["config", "--quiet"], env)
    if result.returncode:
        raise ValueError("Invalid Compose configuration; run docker compose config --quiet locally")
    return expected


def run_case(case, mode, values, expected, *, build=True, keep=False):
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4)
    output = ROOT / "reports" / run_id
    output.mkdir(parents=True)
    env = {**os.environ, **values, "SPAS_RUN_ID": run_id, "SPAS_CASE": case, "PLANNER_MODE": mode}
    os.environ.update({"SPAS_RUN_ID": run_id, "SPAS_CASE": case, "SPAS_COMPONENT": "harness"})
    source = json.loads((ROOT / "SOURCE.json").read_text())
    frozen_expectations = json.dumps(expected, ensure_ascii=False, indent=2) + "\n"
    (output / "expectations.json").write_text(frozen_expectations)
    manifest = {
        "run_id": run_id,
        "case": case,
        "planner_mode": mode,
        "source": source,
        "stand_sha256": source_hash(),
        "expectations_sha256": digest(output / "expectations.json"),
        "gateway_model": values.get("GATEWAY_MODEL") if mode == "gateway" else None,
        "decision_model": values.get("DECISION_MODEL") if mode == "gateway" else None,
        "clock": "one Docker host; UTC event timestamps; monotonic durations; Moscow text view",
        "started_at": datetime.now(UTC).isoformat(),
    }
    bindings = ROOT / "config/gateway.bindings.json"
    if mode == "gateway" and bindings.exists():
        manifest["gateway_bindings"] = json.loads(bindings.read_text())
        (output / "gateway-bindings.json").write_text(bindings.read_text())
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    cmd = compose(env)
    harness = [emit("experiment.start", source_commit=source["commit"], planner_mode=mode)]
    startup_ms = 0
    result = None
    raw_probe = ""
    raw_logs = ""
    error_type = None
    try:
        if build:
            response = command(
                cmd + ["build", "--build-arg", "STAND_SHA=" + manifest["stand_sha256"]],
                env,
                timeout=1200,
            )
            (output / "build.log").write_text(response.stdout)
            if response.returncode:
                raise RuntimeError("Image build failed; see build.log")
        image = command(
            [
                "docker",
                "image",
                "inspect",
                "spas-test:local",
                "--format",
                '{{index .Config.Labels "spas.stand.sha256"}}',
            ],
            env,
        )
        if image.returncode or image.stdout.strip() != manifest["stand_sha256"]:
            raise RuntimeError("Build image first: source hash does not match image label")
        manifest["image_id"] = command(
            ["docker", "image", "inspect", "spas-test:local", "--format", "{{.Id}}"], env
        ).stdout.strip()
        started = time.monotonic()
        response = command(cmd + ["up", "-d", "--wait", "--wait-timeout", "120"], env)
        startup_ms = (time.monotonic() - started) * 1000
        (output / "startup.log").write_text(response.stdout)
        if response.returncode:
            raise RuntimeError("Services not ready; see startup.log")
        harness.append(emit("experiment.stack_ready", duration_ms=startup_ms))
        response = command(cmd + ["run", "--rm", "--no-deps", "-T", "probe"], env, timeout=180)
        raw_probe = response.stdout
        probe_events = parse_events(raw_probe)
        results = [e["result"] for e in probe_events if e["event"] == "experiment.result"]
        result = results[-1] if len(results) == 1 and response.returncode == 0 else None
        if result is None:
            raise RuntimeError("Experiment did not finish; see raw-probe.log")
    except Exception as exc:
        error_type = type(exc).__name__
        harness.append(emit("experiment.error", error_type=error_type))
        print(str(exc), file=sys.stderr)
    finally:
        # Preserve evidence before stopping anything, also when startup/probe failed.
        response = command(cmd + ["logs", "--no-color", "--no-log-prefix"], env)
        raw_logs = response.stdout
        (output / "raw-compose.log").write_text(raw_logs)
        (output / "raw-probe.log").write_text(raw_probe)
        events = harness + parse_events(raw_logs) + parse_events(raw_probe)
        events = [e for e in events if e.get("run_id") == run_id]
        events.sort(key=lambda e: (e["timestamp"], e["component"], e["sequence"]))
        metrics = evaluate(result, events, expected, mode, startup_ms)
        metrics.setdefault("case", case)
        if source_hash() != manifest["stand_sha256"]:
            metrics["checks"].append(
                {
                    "metric": "source_unchanged_during_run",
                    "observed": False,
                    "expected": True,
                    "passed": False,
                }
            )
            metrics["functional_passed"] = metrics["targets_met"] = False
        manifest["error_type"] = error_type
        manifest["finished_at"] = datetime.now(UTC).isoformat()
        for name, data in (
            ("manifest", manifest),
            ("metrics", metrics),
            ("probe", result),
            ("incident", result["incident"] if result else None),
        ):
            (output / (name + ".json")).write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            )
        events.append(
            emit(
                "experiment.finished",
                functional_passed=metrics["functional_passed"],
                targets_met=metrics["targets_met"],
            )
        )
        (output / "events.jsonl").write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events)
        )
        (output / "timeline.log").write_text(timeline(events))
        (output / "report.md").write_text(markdown(metrics, manifest))
        if not keep:
            response = command(cmd + ["down", "--remove-orphans"], env)
            (output / "shutdown.log").write_text(response.stdout)
        print("Отчёт: " + str(output))
    return output, metrics


def suite_summary(results, expected):
    recovery = [m for _, m in results if m.get("case") == "recovery"]
    recovery_attempts = expected["qualification"]["recovery_repetitions"]
    # Count failed/incomplete recovery runs too: denominator is the planned count.
    successes = sum(m.get("recovery_success") is True for m in recovery)
    correct = sum(m.get("diagnosis_correct") is True for m in recovery)
    durations = sorted(m["processing_ms"] for m in recovery if "processing_ms" in m)
    by_case = {}
    for case in expected["cases"]:
        runs = [m for _, m in results if m.get("case") == case]
        planned = recovery_attempts if case == "recovery" else 1
        by_case[case] = {
            "planned": planned,
            "completed_attempts": len(runs),
            "passed": sum(m.get("targets_met") is True for m in runs),
            "all_targets_met": len(runs) == planned
            and all(m.get("targets_met") is True for m in runs),
            "processing_ms": [m.get("processing_ms") for m in runs],
            "llm_total_tokens": [m.get("llm_total_tokens") for m in runs],
        }
    summary = {
        "scope": expected["scope"],
        "attempts": len(results),
        "recovery_attempts": recovery_attempts,
        "recovery_successes": successes,
        "recovery_rate": successes / recovery_attempts,
        "recovery_target": expected["qualification"]["required_recovery_rate"],
        "diagnosis_correct": correct,
        "diagnosis_accuracy": correct / recovery_attempts,
        "diagnosis_accuracy_target": expected["qualification"]["required_diagnosis_accuracy"],
        "recovery_processing_ms_all_completed": {
            "n": len(durations),
            "median": statistics.median(durations) if durations else None,
            "p95_nearest_rank": durations[math.ceil(0.95 * len(durations)) - 1]
            if durations
            else None,
            "max": max(durations) if durations else None,
        },
        "by_case": by_case,
        "all_targets_met": all(row["all_targets_met"] for row in by_case.values())
        and len(results) == recovery_attempts + len(expected["cases"]) - 1,
        "reports": [str(p.relative_to(ROOT)) for p, _ in results],
    }
    return summary


def suite_markdown(summary):
    lines = [
        "# Серия испытаний СПАС",
        "",
        "Все заранее объявленные цели: **"
        + ("PASS" if summary["all_targets_met"] else "FAIL")
        + "**.",
        "",
        "| Сценарий | Запланировано | Прогоны | PASS | Итог |",
        "|---|---:|---:|---:|---|",
    ]
    for case, row in summary["by_case"].items():
        lines.append(
            f"| {case} | {row['planned']} | {row['completed_attempts']} | {row['passed']} | {'PASS' if row['all_targets_met'] else 'FAIL'} |"
        )
    lines += [
        "",
        "Каждая уязвимость проверяется отдельно; один успешный пример не оценивает общую точность обнаружения уязвимостей.",
        "",
        "Отчёты и исходные события:",
        "",
    ]
    for path in summary["reports"]:
        folder = Path(path).name
        lines.append(f"- [{folder}]({folder}/report.md) · [timeline]({folder}/timeline.log)")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Изолированный стенд СПАС")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "check", "stop"):
        commands.add_parser(name)
    for name in ("run", "suite"):
        p = commands.add_parser(name)
        p.add_argument("--mode", choices=["gateway", "stub"], default="gateway")
        p.add_argument("--no-build", action="store_true")
        if name == "run":
            p.add_argument("--case", default="recovery")
            p.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    if args.command == "init":
        path = ROOT / ".env"
        if path.exists():
            print(".env уже существует; оставлен без изменений")
            return
        content = (ROOT / ".env.example").read_text()
        for key in TOKENS:
            content = content.replace(key + "=\n", key + "=" + secrets.token_urlsafe(32) + "\n")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(content)
        print("Создан .env (0600); модели не подключены, контейнеры не запущены")
        return
    values = configuration()
    expected = check_configuration(values)
    if args.command == "check":
        print(
            "Python syntax, source snapshot and Docker Compose: OK; no services/model calls started"
        )
        return
    runtime = ROOT / ".runtime"
    runtime.mkdir(exist_ok=True, mode=0o700)
    with (runtime / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        env = {**os.environ, **values}
        if args.command == "stop":
            response = command(compose(env) + ["down", "--remove-orphans"], env)
            print(response.stdout)
            raise SystemExit(response.returncode)
        if args.mode == "gateway" and not all(
            values.get(k)
            for k in ("GATEWAY_URL", "GATEWAY_MODEL", "DECISION_MODEL", "GATEWAY_API_KEY")
        ):
            raise ValueError(
                "Gateway не настроен. Заполните GATEWAY_URL, GATEWAY_MODEL, DECISION_MODEL, GATEWAY_API_KEY; для явно обозначенного теста без LLM используйте --mode stub"
            )
        running = command(compose(env) + ["ps", "-aq"], env)
        if running.returncode or running.stdout.strip():
            raise ValueError("Для нового прогона нужен чистый стенд: сначала ./standctl stop")
        cases = (
            [args.case]
            if args.command == "run"
            else ["recovery"] * expected["qualification"]["recovery_repetitions"]
            + [c for c in expected["cases"] if c != "recovery"]
        )
        if any(c not in expected["cases"] for c in cases):
            raise ValueError("Unknown case; see config/expectations.json")
        results = []
        for i, case in enumerate(cases):
            results.append(
                run_case(
                    case,
                    args.mode,
                    values,
                    expected,
                    build=(not args.no_build and i == 0),
                    keep=getattr(args, "keep", False),
                )
            )
        if args.command == "suite":
            path = ROOT / "reports" / (datetime.now(UTC).strftime("suite-%Y%m%dT%H%M%S") + ".json")
            summary = suite_summary(results, expected)
            path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
            path.with_suffix(".md").write_text(suite_markdown(summary))
            print("Сводка: " + str(path))
        raise SystemExit(0 if all(m["targets_met"] for _, m in results) else 1)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError, BlockingIOError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None
