"""СПАС в терминале · маршрут, журнал и источники."""

import argparse
import asyncio
import sys
from math import isfinite

import httpx

from .client import DEFAULT_ORIGIN, IncidentAPI, loopback_origin
from .fixture import FIXED_NOW, Demo
from .ui import Screen, application


def poll_interval(value):
    try:
        seconds = float(value)
        if isfinite(seconds) and 0.5 <= seconds <= 60:
            return seconds
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Интервал обновления должен быть от 0,5 до 60 секунд")


async def run(args):
    if args.fixture:
        app, start = application(
            Screen("ДЕМО"), Demo(), interval=args.interval, clock=lambda: FIXED_NOW
        )
        await app.run_async(pre_run=start)
        return
    async with httpx.AsyncClient(trust_env=False) as client:
        app, start = application(
            Screen("ЭФИР"), IncidentAPI(client, args.url), interval=args.interval
        )
        await app.run_async(pre_run=start)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--url", help=f"Адрес локального API, по умолчанию {DEFAULT_ORIGIN}")
    source.add_argument(
        "--fixture", action="store_true", help="Офлайн-демо с синтетическими данными"
    )
    parser.add_argument("--interval", type=poll_interval, default=1.5, help="Опрос API в секундах")
    args = parser.parse_args(argv)
    try:
        args.url = loopback_origin(args.url if args.url is not None else DEFAULT_ORIGIN)
    except ValueError as exc:
        parser.error(str(exc))
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.exit(2, "Для TUI нужен интерактивный терминал.\n")
    try:
        asyncio.run(run(args))
    except (KeyboardInterrupt, EOFError):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
