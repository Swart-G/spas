import asyncio
from datetime import timedelta

from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from apps.incident_tui.client import ReadError
from apps.incident_tui.fixture import FIXED_NOW, Demo, fixture_id
from apps.incident_tui.ui import Screen, application, poll, rendering


async def state():
    demo = Demo()
    screen = Screen("ДЕМО", incidents=await demo.incidents(), list_ready=True)
    screen.select()
    screen.update_detail(await demo.detail(screen.selected), FIXED_NOW)
    return screen


def output(screen, columns=125, rows=24):
    rendered = rendering(screen, columns, rows, FIXED_NOW + timedelta(seconds=4), 0)
    text = fragment_list_to_text(rendered)
    assert len(text.splitlines()) <= rows
    assert all(get_cwidth(row) < columns for row in text.splitlines())
    return text


async def test_adaptive_layout_and_confirmed_sources():
    screen = await state()
    wide = output(screen)
    assert "Офлайн · синтетические данные" in wide
    assert "В работе · Verification · 16,0 с" in wide
    assert "Orchestrator → Diagnostic" in wide
    assert all(
        f"{name}" in wide
        for name in ("Orchestrator", "Diagnostic", "Worker", "Safety/Executor", "Verification")
    )
    assert "╭" in wide and "▲" in wide and "▼" in wide
    assert "По маршруту / журналу" in wide
    screen.view = "timeline"
    timeline = output(screen)
    assert "Worker → Orchestrator" in timeline
    screen.view = "graph"
    assert "Повтор диагностики" in wide
    compact = output(screen, 80)
    assert "◆ Verification" in compact and "Safety/Executor" in compact
    compact_tree = output(screen, 48, 16)
    assert "└─ ◆ Verification" in compact_tree
    assert "Запрос к Executor" not in compact
    screen.view = "sources"
    narrow = output(screen, 48, 16)
    assert "ПОДТВЕРЖДЁННЫЕ ССЫЛКИ" in narrow
    assert fixture_id(6) in narrow and "demo-service-v1" in narrow
    assert output(screen, 17, 7)


async def test_keyboard_filters_selects_switches_view_and_quits():
    class Terminal(DummyOutput):
        def get_size(self):
            return Size(rows=24, columns=80)

    screen, demo = Screen("ДЕМО"), Demo()
    with create_pipe_input() as keyboard:
        app, start = application(
            screen, demo, interval=1, clock=lambda: FIXED_NOW, input=keyboard, output=Terminal()
        )
        ready = asyncio.Event()

        def after_render(app):
            if screen.detail and screen.help:
                ready.set()

        app.after_render += after_render
        task = asyncio.create_task(app.run_async(pre_run=start))
        keyboard.send_text("\x1b[Bff\t?")
        async with asyncio.timeout(3):
            await ready.wait()
            assert screen.selected == fixture_id(3)
            assert screen.filter == 2 and screen.view == "timeline"
            assert "КЛАВИШИ" in output(screen, 80)
            keyboard.send_text("q")
            await task


async def test_poll_retains_snapshot_during_disconnect_then_accepts_empty_list():
    screen = await state()
    original = screen.detail
    seen = asyncio.Queue()
    refresh = asyncio.Event()

    class Source:
        unavailable = True

        async def incidents(self):
            if self.unavailable:
                raise ReadError("Нет соединения со СПАС")
            return ()

    source = Source()
    worker = asyncio.create_task(
        poll(screen, source, refresh, lambda: seen.put_nowait(True), 1, lambda: FIXED_NOW)
    )
    try:
        async with asyncio.timeout(3):
            await seen.get()
            assert screen.detail is original
            assert "Снимок сохранён" in output(screen)
            assert "Verification · 12,0 с" in output(screen)
            source.unavailable = False
            refresh.set()
            await seen.get()
            assert screen.detail is None
            assert "Инцидентов пока нет" in output(screen)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_graph_refusal_and_manual_replay_remain_visible_without_motion():
    screen = await state()
    screen.select(1)
    screen.update_detail(await Demo().detail(screen.selected), FIXED_NOW)
    screen.playback.motion = False
    screen.playback.replay()
    screen.playback.step(1)
    wide = output(screen)
    assert "Отказ Safety" in wide and "× Worker" in output(screen, 80)
    assert "без анимации" in wide and "●" not in wide
    assert "Повтор 1/" in wide and "Diagnostic → Orchestrator" in wide
    screen.select(1)
    assert not screen.playback.recorded
