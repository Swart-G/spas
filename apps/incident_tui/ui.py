"""Keyboard-driven views of the selected incident."""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic

from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import FormattedTextControl, Layout, Window
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from .client import ReadError
from .graph import STAGES as GRAPH_STAGES
from .graph import Card, diagram
from .model import ACTIVE, REASONS, STAGES, Activity, Detail, Incident, duration
from .transfer import Playback, Transfer, transfers

FILTERS = ("Все", "Активные", "Сверка", "Сбои", "Подтверждённые")
VIEWS = ("graph", "timeline", "sources")
VIEW_NAMES = {"graph": "Граф", "timeline": "Журнал UTC", "sources": "Источники"}
MARK_STYLE = {
    "›": "class:active",
    "✓": "class:ok",
    "×": "class:bad",
    "!": "class:warn",
    "?": "class:warn",
    "↺": "class:warn",
    "○": "class:muted",
    "·": "class:muted",
}
STYLE = Style.from_dict(
    {
        "": "bg:#0e161f #d5e0e9",
        "header": "bg:#1a2938 #eff7fc bold",
        "footer": "bg:#1a2938 #bbcede",
        "section": "#7bd9e8 bold",
        "active": "#8ce1f0 bold",
        "ok": "#a7e4ba",
        "warn": "#f0ca85",
        "bad": "#ff9d9a",
        "muted": "#97aabd",
        "rule": "#3e566b",
        "selected": "bg:#243f52 #f2faff bold",
        "graph-grid": "bg:#101b27 #334858",
        "graph-guide": "bg:#101b27 #456075",
        "graph-border": "bg:#142434 #5d788e",
        "graph-focus": "bg:#1b3347 #8ce1f0 bold",
        "graph-title": "bg:#142434 #d9e8f1 bold",
        "graph-title-active": "bg:#1b3347 #e6fbff bold",
        "graph-note": "bg:#142434",
        "graph-link": "bg:#101b27 #69badb",
        "graph-inferred": "bg:#101b27 #d4ae80",
        "graph-highlight": "bg:#101b27 #8ce1f0 bold",
        "graph-spark": "bg:#24728a #f1ffff bold",
    }
)


@dataclass
class Screen:
    source: str
    incidents: tuple[Incident, ...] = ()
    selected: str | None = None
    detail: Detail | None = None
    filter: int = 0
    view: str = "graph"
    scroll: int = 0
    help: bool = False
    list_ready: bool = False
    list_error: str = ""
    detail_error: str = ""
    observed_at: datetime | None = None
    routes: tuple[Transfer, ...] = ()
    playback: Playback = field(default_factory=Playback)

    @property
    def visible(self):
        def include(item):
            review = item.badge[0] == "!"
            flags = (
                True,
                item.status in ACTIVE and not review,
                review,
                item.status == "failed" and not review,
                item.status == "resolved",
            )
            return flags[self.filter]

        return tuple(item for item in self.incidents if include(item))

    def select(self, offset=0):
        options = [item.id for item in self.visible]
        if options:
            index = options.index(self.selected) if self.selected in options else 0
            selected = options[max(0, min(len(options) - 1, index + offset))]
        else:
            selected = None
        if selected != self.selected:
            self.selected, self.detail, self.detail_error = selected, None, ""
            self.scroll, self.routes = 0, ()
            self.playback.reset()

    def update_detail(self, detail, now):
        self.routes = transfers(detail.activity)
        self.playback.observe(self.routes)
        self.detail, self.observed_at, self.detail_error = detail, now, ""


def line(value="", style=""):
    return [(style, value)]


def fit(value, width):
    if width <= 0:
        return ""
    if get_cwidth(value) <= width:
        return value
    if width == 1:
        return "…"
    while get_cwidth(value) >= width:
        value = value[:-1]
    return value + "…"


def fitted(parts, width, pad=False):
    row = []
    rest = width
    for style, value in parts:
        if rest <= 0:
            break
        value = fit(value, rest)
        row.append((style, value))
        rest -= get_cwidth(value)
    if pad and rest:
        row.append(("", " " * rest))
    return row


def marked(mark, description):
    return [(MARK_STYLE.get(mark, ""), mark + " "), ("", description)]


def elapsed_text(value: timedelta):
    seconds = value.total_seconds()
    if seconds < 1:
        return f"{seconds * 1000:.0f} мс"
    if seconds < 60:
        return f"{seconds:.1f} с".replace(".", ",")
    minutes, seconds = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes} мин {seconds:02d} с"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes:02d} мин"


def selected_list(screen, height, *, wide):
    incidents = screen.visible
    heading = [
        line(f"ИНЦИДЕНТЫ   {len(incidents)}/{len(screen.incidents)}", "class:section"),
        line(f"f   Фильтр · {FILTERS[screen.filter]}", "class:muted"),
    ]
    if not incidents:
        if screen.list_error and not screen.list_ready:
            message = "Связь с API недоступна"
        elif not screen.list_ready:
            message = "Читаю список…"
        else:
            message = "Нет совпадений" if screen.incidents else "Инцидентов пока нет"
        return heading + [line(message, "class:muted")]

    index = next(i for i, item in enumerate(incidents) if item.id == screen.selected)
    capacity = max(1, (height - len(heading)) // (2 if wide else 1))
    start = max(0, min(index - capacity + 1, len(incidents) - capacity))
    for item in incidents[start : start + capacity]:
        selected = item.id == screen.selected
        mark, label = item.badge
        pointer = "▸" if selected else " "
        code = item.id[:8]
        if wide:
            heading.append(
                line(f"{pointer} {item.caption}  {code}", "class:selected" if selected else "")
            )
            heading.append([("", "  ")] + marked(mark, label))
        else:
            heading.append(
                line(f"{pointer} {code}  {mark} {label}", "class:selected" if selected else "")
            )
    return heading


def current_incident(screen):
    if screen.detail:
        return screen.detail.incident
    return next((item for item in screen.incidents if item.id == screen.selected), None)


def active_label(screen, item, active, now):
    if active and active.stage:
        freshness = screen.observed_at if screen.detail_error or screen.list_error else now
        age = duration(active.at, freshness)
        suffix = " · " + elapsed_text(age) if age is not None else ""
        return f"В работе · {STAGES[active.stage]}{suffix}"
    if item.status in ACTIVE and item.next_stage:
        label = "Следующий" if screen.detail and screen.detail.has_audit else "Этап по снимку"
        return f"{label} · {STAGES[item.next_stage]}"
    return ""


def stage_state(item, stage, activity, active):
    latest = next(
        (
            event
            for event in reversed(activity)
            if event.stage == stage
            and (event.attempt == item.attempt or event.attempt is None or stage == "triage")
            and event.kind not in {"detected", "reconciled"}
        ),
        None,
    )
    return node_state(item, stage, latest, active)


def route(screen, now):
    item = current_incident(screen)
    rows = [line("МАРШРУТ", "class:section")]
    if item is None:
        return rows
    activity = screen.detail.activity if screen.detail else ()
    active = screen.detail.active_event if screen.detail else None
    badge, status = item.badge
    rows.append(marked(badge, status + (f"  /  попытка {item.attempt}" if item.attempt else "")))
    if label := active_label(screen, item, active, now):
        rows.append(line(label, "class:active"))
    if item.error:
        rows.append(line(REASONS[item.error], "class:warn"))
    if item.attempt == 2:
        rows.append(line("↺ Повтор диагностики", "class:warn"))
    rows.append(line())

    for stage, name in (
        ("triage", "Orchestrator / Triage"),
        ("diagnosis", "Diagnostic"),
        ("remediation", "Worker"),
        ("executor", "Safety/Executor"),
        ("verification", "Verification"),
    ):
        mark, label = stage_state(item, stage, activity, active)
        rows.append([("class:rule", "│ "), *marked(mark, name)])
        rows.append([("class:rule", "│ "), ("class:muted", "  " + label)])
    last_edge = next((event for event in reversed(activity) if event.edge), None)
    if last_edge:
        rows.extend(
            [
                line(),
                line("ПОСЛЕДНЯЯ ПЕРЕДАЧА", "class:section"),
                line(" → ".join(last_edge.edge), "class:active"),
                line(edge_source(last_edge), "class:muted"),
            ]
        )
    return rows


def node_state(item: Incident, stage, event: Activity | None, active):
    if event:
        if event.kind == "dispatch" and event is not active:
            return "○", "Отправлено"
        if event.kind == "execution_start" and (
            item.needs_review or item.status not in ACTIVE or not active
        ):
            return "?", "Итог неизвестен"
        if event.kind in {"dispatch", "execution_start"}:
            return "›", "В работе"
        return event.mark, event.label
    if item.status in ACTIVE and item.next_stage == stage:
        return "○", "Текущий этап"
    return "·", "Нет записи"


def edge_source(event):
    if not event.inferred:
        return "Записаны обе роли"
    return "По журналу Executor" if event.stage == "executor" else "По маршруту этапа"


def view_heading(view):
    return [
        ("class:selected" if tab == view else "class:muted", f" {VIEW_NAMES[tab]} ")
        for tab in VIEWS
    ]


def detail_rows(screen, *, view, width):
    detail = screen.detail
    if detail is None:
        if screen.detail_error:
            return [line(screen.detail_error, "class:warn")]
        return [line("Читаю карточку…" if screen.selected else "Выберите инцидент", "class:muted")]
    if view == "sources":
        rows = [line("ПОДТВЕРЖДЁННЫЕ ССЫЛКИ", "class:section")]
        for source in detail.sources:
            label = {
                "case": "Проверенный случай",
                "conflict": "Противоречащий случай",
                "instruction": "Разрешённая инструкция",
            }[source.kind]
            provenance = f"Diagnostic · {source.message[:8]}" if source.message else "Снимок СПАС"
            rows.append(line(f"{label}  ·  {provenance}", "class:muted"))
            rows.extend(line(source.id[i : i + width]) for i in range(0, len(source.id), width))
        if not detail.sources:
            rows.append(line("Ссылок в истории пока нет", "class:muted"))
        return rows

    rows = []
    if not detail.has_audit:
        rows.append(line("! Аудит недоступен · результаты из истории", "class:warn"))
    for event in reversed(detail.activity):
        clock = event.at.strftime("%H:%M:%S") if event.at else "──:──:──"
        style = MARK_STYLE[event.mark]
        rows.append([("class:muted", clock + " "), (style, event.mark + " " + event.label)])
        details = []
        if event.edge:
            details.append(" → ".join(event.edge))
            if event.inferred:
                details.append("по этапу" if event.stage != "executor" else "по журналу")
        elif event.stage:
            details.append(STAGES.get(event.stage, "Safety/Executor"))
        if event.attempt:
            details.append(f"поп. {event.attempt}")
        if event.elapsed is not None:
            details.append(elapsed_text(event.elapsed))
        if event.message:
            details.append(f"ID {event.message[:8]}")
        if details:
            rows.extend(wrapped("  ·  ".join(details), width, "class:muted"))
        if event.reason:
            rows.extend(wrapped(event.reason, width, "class:warn"))
    return rows or [line("Событий пока нет", "class:muted")]


def cards_for(item, activity, active):
    badge, status = item.badge
    root_status = status + (f" / попытка {item.attempt}" if item.attempt else "")
    cards = {
        "root": Card("Orchestrator", badge, root_status, bool(active and active.stage == "triage"))
    }
    for stage in GRAPH_STAGES:
        name = STAGES.get(stage, "Safety/Executor")
        mark, note = stage_state(item, stage, activity, active)
        note = {"Результат агента": "Готов" if mark == "✓" else "Ошибка этапа"}.get(note, note)
        cards[stage] = Card(name, mark, note, mark == "›")
    return cards


def graph_rows(screen, now, tick, width, height):
    item = current_incident(screen)
    if item is None:
        return [line("Выберите инцидент", "class:muted")]
    active = screen.detail.active_event if screen.detail else None
    activity = screen.detail.activity if screen.detail else ()
    cards = cards_for(item, activity, active)
    frame, progress = screen.playback.frame(tick)
    lead = active_label(screen, item, active, now) or item.badge[1]
    if cards["executor"].note == "Отказ Safety":
        lead += " · Отказ Safety"
    if item.attempt == 2:
        lead += " · ↺ Повтор диагностики"
    mode = screen.playback.caption
    if screen.source == "ДЕМО" and mode.startswith("Эфир"):
        mode = mode.replace("Эфир", "Снимок", 1)
    heading = [(MARK_STYLE[item.badge[0]], lead), ("class:muted", "   " + mode)]
    if get_cwidth(lead) + get_cwidth(mode) + 3 > width and (
        not screen.playback.motion or frame or screen.playback.caption != "Эфир"
    ):
        heading = [("class:section", mode + "  "), (MARK_STYLE[item.badge[0]], lead)]

    edge = frame or (screen.routes[-1] if screen.routes else None)
    trace = line("Передач в журнале пока нет", "class:muted")
    if edge:
        label = "обе роли записаны"
        if edge.event.inferred:
            label = "по журналу Executor" if edge.stage == "executor" else "по маршруту"
        stage = " · Verification" if edge.stage == "verification" else ""
        style = "class:graph-inferred" if edge.event.inferred else "class:active"
        trace = [
            (style, " → ".join(edge.route)),
            ("class:muted", f"   {label} · {edge.id[:8]}{stage}"),
        ]
    legend = [
        ("class:graph-link", "━━  Обе роли записаны    "),
        ("class:graph-inferred", "┄┄  По маршруту / журналу"),
    ]

    dense = height < 20
    if width >= 62 and height >= 17:
        board = diagram(cards, screen.routes, frame, progress, width=width, dense=dense)
        return [heading, *board, trace, legend]

    # At narrow widths the same hierarchy and selected direction read as a compact tree.
    rows = [heading, trace]
    if frame and progress is not None:
        span = min(width, 31)
        position = round(progress * (span - 1))
        rows.append(line("─" * position + "●" + "─" * (span - position - 1), "class:graph-spark"))
    for stage, prefix in (
        ("root", ""),
        ("diagnosis", "├─ "),
        ("remediation", "├─ "),
        ("executor", "│  └─ "),
        ("verification", "└─ "),
    ):
        node = cards[stage]
        rows.append(
            [
                ("class:graph-guide", prefix),
                (MARK_STYLE[node.mark], f"{'◆' if node.active else node.mark} {node.title}"),
                ("class:muted", "  " + node.note),
            ]
        )
    return rows


def wrapped(value, width, style):
    rows = []
    current = ""
    for word in value.split():
        candidate = " ".join(part for part in (current, word) if part)
        if current and get_cwidth(candidate) > width:
            rows.append(line(current, style))
            current = word
        else:
            current = candidate
    if current:
        rows.append(line(current, style))
    return rows


def pane(rows, width, height, offset=0):
    offset = min(max(0, len(rows) - height), offset)
    return [fitted(row, width, pad=True) for row in rows[offset : offset + height]]


def wide_view(width, height):
    return width >= 105 and height >= 22


def compact_list_height(room):
    return min(6, max(2, room // 3))


def side_by_side(columns, height):
    divider = line(" │ ", "class:rule")
    rows = []
    for index in range(height):
        row = []
        for column, span in columns:
            if row:
                row.extend(divider)
            row.extend(column[index] if index < len(column) else line(" " * span))
        rows.append(row)
    return rows


def list_height(room, view):
    return min(4, compact_list_height(room)) if view == "graph" else compact_list_height(room)


def rendering(screen, width, height, now, tick):
    # Leave the last column free to avoid the terminal's implicit wrap.
    width = max(1, width - 1)
    if screen.view != "graph" or screen.help:
        screen.playback.frame(tick)
    if height < 4:
        return FormattedText(fitted(line("СПАС  ·  q выход", "class:header"), width))
    status = screen.list_error or screen.detail_error
    if status:
        status = ("Снимок сохранён · " if screen.detail else "") + status
    elif screen.source == "ДЕМО":
        status = "Офлайн · синтетические данные"
    elif screen.list_ready:
        status = "Локальный API · только чтение"
    else:
        status = "Подключение к локальному API…"

    title = f" СПАС  /  {screen.source}   {status}"
    footer = (
        " ↑↓ выбор   Tab вид   [ повтор   ] шаг   Space пауза   g к эфиру   ?   q выход"
        if screen.view == "graph"
        else " ↑↓ выбор   f фильтр   Tab вид   PgUp/Dn листать   r обновить   ?   q выход"
    )
    if screen.source == "ДЕМО":
        footer = footer.replace("g к эфиру", "g к снимку")
    if width < 66:
        footer = (
            " Tab вид  [ повтор  ] шаг  ? помощь  q выход"
            if screen.view == "graph"
            else " q выход  ? помощь   ↑↓ выбор   f   Tab   r"
        )
    room = height - 2
    wide = wide_view(width + 1, height)
    if screen.help:
        body = [
            line("КЛАВИШИ", "class:section"),
            line(),
            line("↑ ↓ / j k    Выбрать инцидент"),
            line("f            Сменить фильтр"),
            line("Tab          Граф, журнал или источники"),
            line("[ / ]        Повтор подтверждённых передач / шаг"),
            line("Space / g    Пауза или продолжение / к эфиру"),
            line("PgUp / PgDn  Прокрутить выбранную панель"),
            line("r            Обновить список и карточку"),
            line("? / Esc      Закрыть помощь"),
            line("q / Ctrl+C   Выйти"),
        ]
    elif wide:
        left_width = 28
        left = pane(selected_list(screen, room, wide=True), left_width, room)
        if screen.view == "graph":
            graph_width = width - left_width - 3
            graph = [view_heading("graph")] + graph_rows(screen, now, tick, graph_width, room - 1)
            body = side_by_side(
                ((left, left_width), (pane(graph, graph_width, room), graph_width)), room
            )
        else:
            middle_width = 33
            right_width = width - left_width - middle_width - 6
            middle = pane(route(screen, now), middle_width, room)
            right = [fitted(view_heading(screen.view), right_width, pad=True)] + pane(
                detail_rows(screen, view=screen.view, width=right_width),
                right_width,
                room - 1,
                screen.scroll,
            )
            body = side_by_side(
                ((left, left_width), (middle, middle_width), (right, right_width)), room
            )
    else:
        height_for_list = list_height(room, screen.view)
        top = selected_list(screen, height_for_list, wide=False)[:height_for_list]
        body = top + [view_heading(screen.view)]
        remaining = max(0, room - len(body))
        rows = (
            graph_rows(screen, now, tick, width, remaining)
            if screen.view == "graph"
            else detail_rows(screen, view=screen.view, width=width)
        )
        body.extend(pane(rows, width, remaining, screen.scroll))

    output = fitted(line(title.ljust(width), "class:header"), width)
    for index in range(room):
        output += line("\n") + fitted(body[index] if index < len(body) else [], width)
    output += line("\n") + fitted(line(footer.ljust(width), "class:footer"), width)
    return FormattedText(output)


async def poll(screen, source, refresh, changed, interval, clock):
    while True:
        refresh.clear()
        try:
            screen.incidents = await source.incidents()
            screen.list_ready, screen.list_error = True, ""
            screen.select()
        except ReadError as exc:
            screen.list_error = str(exc)
        changed()
        selected = screen.selected
        if selected and not screen.list_error:
            try:
                detail = await source.detail(selected)
            except ReadError as exc:
                if selected == screen.selected:
                    screen.detail_error = str(exc)
            else:
                if selected == screen.selected:
                    screen.update_detail(detail, clock())
            changed()
        try:
            await asyncio.wait_for(refresh.wait(), interval)
        except TimeoutError:
            pass


def application(
    screen, source, *, interval, clock=lambda: datetime.now(UTC), input=None, output=None
):
    bindings, refresh = KeyBindings(), asyncio.Event()

    @bindings.add("q")
    @bindings.add("c-c")
    def quit_app(event):
        event.app.exit()

    @bindings.add("r")
    def reload_data(event):
        refresh.set()

    @bindings.add("up")
    @bindings.add("k")
    @bindings.add("down")
    @bindings.add("j")
    def change_selection(event):
        key = event.key_sequence[-1].key
        old = screen.selected
        screen.select(-1 if key in {"up", "k"} else 1)
        if old != screen.selected:
            refresh.set()

    @bindings.add("f")
    def change_filter(event):
        screen.filter = (screen.filter + 1) % len(FILTERS)
        screen.select()
        refresh.set()

    @bindings.add("tab")
    def change_view(event):
        screen.view = VIEWS[(VIEWS.index(screen.view) + 1) % len(VIEWS)]
        screen.scroll = 0

    @bindings.add("g")
    def follow_live(event):
        screen.view, screen.scroll = "graph", 0
        screen.playback.live()

    @bindings.add("[")
    def replay(event):
        screen.view, screen.scroll = "graph", 0
        screen.playback.replay()

    @bindings.add("]")
    def step(event):
        screen.view, screen.scroll = "graph", 0
        screen.playback.step(monotonic())

    @bindings.add(" ")
    def pause(event):
        if screen.view == "graph":
            screen.playback.toggle_pause(monotonic())

    @bindings.add("pageup")
    @bindings.add("pagedown")
    def scroll(event):
        if screen.view == "graph":
            return
        size = event.app.output.get_size()
        key = event.key_sequence[-1].key
        if key == "pageup":
            screen.scroll = max(0, screen.scroll - 5)
            return
        wide = wide_view(size.columns, size.rows)
        width = max(1, size.columns - (68 if wide else 1))
        room = size.rows - (3 if wide else 3 + compact_list_height(size.rows - 2))
        rows = detail_rows(screen, view=screen.view, width=width)
        screen.scroll = min(max(0, len(rows) - room), screen.scroll + 5)

    @bindings.add("?")
    @bindings.add("escape")
    def help_panel(event):
        screen.help = event.key_sequence[-1].key == "?" and not screen.help

    def draw():
        size = app.output.get_size()
        return rendering(screen, size.columns, size.rows, clock(), monotonic())

    window = Window(FormattedTextControl(draw), wrap_lines=False, always_hide_cursor=True)
    app = Application(
        layout=Layout(window),
        key_bindings=bindings,
        style=STYLE,
        full_screen=True,
        refresh_interval=0.09 if screen.playback.motion else 0.25,
        input=input,
        output=output,
    )

    def start():
        app.create_background_task(poll(screen, source, refresh, app.invalidate, interval, clock))

    return app, start
