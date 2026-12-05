"""СПАС в терминале · маршрут, журнал и источники."""

import argparse
import asyncio
import os
import sys
from math import isfinite

import httpx

from apps.incident_tui.client import DEFAULT_ORIGIN, IncidentAPI, compose_origin, loopback_origin
from apps.incident_tui.fixture import FIXED_NOW, Demo
from apps.incident_tui.terminal import launch_terminal
from apps.incident_tui.transfer import Playback
from apps.incident_tui.ui import Screen, application


def poll_interval(value):
    try:
        seconds = float(value)
        if isfinite(seconds) and 0.5 <= seconds <= 60:
            return seconds
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Интервал обновления должен быть от 0,5 до 60 секунд")


async def run(args):
    screen = Screen(
        "ДЕМО" if args.fixture else "ЭФИР", playback=Playback(motion=not args.no_motion)
    )
    if args.fixture:
        app, start = application(screen, Demo(), interval=args.interval, clock=lambda: FIXED_NOW)
        await app.run_async(pre_run=start)
        return
    async with httpx.AsyncClient(trust_env=False) as client:
        app, start = application(screen, IncidentAPI(client, args.url), interval=args.interval)
        await app.run_async(pre_run=start)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--url", help=f"Адрес локального API, по умолчанию {DEFAULT_ORIGIN} или SPAS_LOCAL_PORT"
    )
    source.add_argument(
        "--fixture", action="store_true", help="Офлайн-демо с синтетическими данными"
    )
    parser.add_argument("--interval", type=poll_interval, default=1.5, help="Опрос API в секундах")
    parser.add_argument("--no-motion", action="store_true", help="Граф без анимации передач")
    command_line = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(command_line)
    if not args.fixture:
        try:
            args.url = (
                loopback_origin(args.url)
                if args.url is not None
                else compose_origin(os.environ.get("SPAS_LOCAL_PORT"))
            )
        except ValueError as exc:
            parser.error(str(exc))
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        if (
            getattr(sys, "frozen", False)
            and not sys.stdin.isatty()
            and not sys.stdout.isatty()
            and launch_terminal(sys.executable, command_line)
        ):
            return 0
        parser.exit(2, "Для TUI нужен интерактивный терминал.\n")
    try:
        asyncio.run(run(args))
    except (KeyboardInterrupt, EOFError):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
