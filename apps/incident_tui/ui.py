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
from .model import ACTIVE, REASONS, STAGES, Activity, Detail, Incident, duration

FILTERS = ("Все", "Активные", "Сверка", "Сбои", "Подтверждённые")
VIEWS = ("route", "timeline", "sources")
VIEW_NAMES = {"route": "Маршрут", "timeline": "Журнал UTC", "sources": "Источники"}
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
        "flash": "bg:#315266 #f2faff bold",
    }
)


@dataclass
class Screen:
    source: str
    incidents: tuple[Incident, ...] = ()
    selected: str | None = None
    detail: Detail | None = None
    filter: int = 0
    view: str = "route"
    scroll: int = 0
    help: bool = False
    list_ready: bool = False
    list_error: str = ""
    detail_error: str = ""
    observed_at: datetime | None = None
    flash_until: float = 0
    flash_keys: set[tuple[str, int | str]] = field(default_factory=set)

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
            self.scroll, self.flash_until = 0, 0
            self.flash_keys.clear()

    def update_detail(self, detail, now):
        if self.detail and self.detail.has_audit and detail.has_audit:
            old_keys = {item.key for item in self.detail.activity}
            # Highlight new durable records. History-only fallbacks can be superseded by audit.
            fresh = {
                item.key
                for item in detail.activity
                if item.key[0] != "history" and item.key not in old_keys
            }
            if fresh:
                self.flash_keys, self.flash_until = fresh, monotonic() + 1.1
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


def is_flashing(screen, event, tick):
    return tick < screen.flash_until and event.key in screen.flash_keys and int(tick * 6) % 2 == 1


def route(screen, now, *, wide, tick):
    item = current_incident(screen)
    if item is None:
        return [line("МАРШРУТ", "class:section")]
    detail = screen.detail
    activity = detail.activity if detail else ()
    active = detail.active_event if detail else None
    badge, status = item.badge
    rows = [
        line("МАРШРУТ  ·  " + item.caption, "class:section"),
        marked(badge, status + (f"  /  попытка {item.attempt}" if item.attempt else "")),
    ]
    if active and active.stage:
        freshness = screen.observed_at if screen.detail_error or screen.list_error else now
        age = duration(active.at, freshness)
        suffix = " · " + elapsed_text(age) if age is not None else ""
        rows.append(line(f"В работе · {STAGES[active.stage]}{suffix}", "class:active"))
    elif item.status in ACTIVE and item.next_stage:
        label = "Следующий" if detail and detail.has_audit else "Этап по снимку"
        rows.append(line(f"{label} · {STAGES[item.next_stage]}", "class:muted"))
    if item.error:
        rows.append(line(REASONS[item.error], "class:warn"))
    if item.attempt == 2:
        rows.append(line("↺ Повтор диагностики", "class:warn"))
    if wide:
        rows.append(line())

    for stage, name in (
        ("triage", "Orchestrator / Triage"),
        ("diagnosis", "Diagnostic"),
        ("remediation", "Worker"),
        ("executor", "Safety/Executor"),
        ("verification", "Verification"),
    ):
        related = [
            event
            for event in activity
            if event.stage == stage
            and (event.attempt == item.attempt or event.attempt is None or stage == "triage")
            and event.kind not in {"detected", "reconciled"}
        ]
        latest = related[-1] if related else None
        mark, label = node_state(item, stage, latest, active)
        rows.append(
            [
                ("class:rule", "│ "),
                *marked(mark, name),
                ("class:muted", "  " + label if not wide else ""),
            ]
        )
        if wide:
            rows.append([("class:rule", "│ "), ("class:muted", "  " + label)])
    last_edge = next((event for event in reversed(activity) if event.edge), None)
    if last_edge:
        if wide:
            rows.append(line())
        rows.append(line("ПОСЛЕДНЯЯ ПЕРЕДАЧА", "class:section"))
        style = "class:flash" if is_flashing(screen, last_edge, tick) else "class:active"
        rows.append(line(" → ".join(last_edge.edge), style))
        rows.append(line(edge_source(last_edge), "class:muted"))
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


def view_heading(view, *, wide):
    options = VIEWS[1:] if wide else VIEWS
    return [
        ("class:selected" if tab == view else "class:muted", f" {VIEW_NAMES[tab]} ")
        for tab in options
    ]


def detail_rows(screen, now, *, view, tick, width):
    if view == "route":
        return route(screen, now, wide=False, tick=tick)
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
        style = "class:flash" if is_flashing(screen, event, tick) else MARK_STYLE[event.mark]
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


def rendering(screen, width, height, now, tick):
    # Leave the last column free to avoid the terminal's implicit wrap.
    width = max(1, width - 1)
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
    footer = " ↑↓ выбор   f фильтр   Tab вид   PgUp/Dn листать   r обновить   ?   q выход"
    if width < 66:
        footer = " q выход  ? помощь   ↑↓ выбор   f   Tab   r"
    room = height - 2
    wide = wide_view(width + 1, height)
    if screen.help:
        body = [
            line("КЛАВИШИ", "class:section"),
            line(),
            line("↑ ↓ / j k    Выбрать инцидент"),
            line("f            Сменить фильтр"),
            line("Tab          Маршрут, журнал или источники"),
            line("PgUp / PgDn  Прокрутить выбранную панель"),
            line("r            Обновить список и карточку"),
            line("? / Esc      Закрыть помощь"),
            line("q / Ctrl+C   Выйти"),
        ]
    elif wide:
        left_width, middle_width = 28, 33
        right_width = width - left_width - middle_width - 6
        view = "sources" if screen.view == "sources" else "timeline"
        left = pane(selected_list(screen, room, wide=True), left_width, room)
        middle = pane(route(screen, now, wide=True, tick=tick), middle_width, room)
        right = [fitted(view_heading(view, wide=True), right_width, pad=True)] + pane(
            detail_rows(screen, now, view=view, tick=tick, width=right_width),
            right_width,
            room - 1,
            screen.scroll,
        )
        divider = line(" │ ", "class:rule")
        body = []
        columns = ((left, left_width), (middle, middle_width), (right, right_width))
        for index in range(room):
            row = []
            for column, span in columns:
                if row:
                    row.extend(divider)
                row.extend(column[index] if index < len(column) else line(" " * span))
            body.append(row)
    else:
        list_height = compact_list_height(room)
        top = selected_list(screen, list_height, wide=False)[:list_height]
        view = screen.view
        body = top + [view_heading(view, wide=False)]
        body.extend(
            pane(
                detail_rows(screen, now, view=view, tick=tick, width=width),
                width,
                max(0, room - len(body)),
                screen.scroll,
            )
        )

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
        size = event.app.output.get_size()
        if wide_view(size.columns, size.rows):
            screen.view = "timeline" if screen.view == "sources" else "sources"
        else:
            screen.view = VIEWS[(VIEWS.index(screen.view) + 1) % len(VIEWS)]
        screen.scroll = 0

    @bindings.add("pageup")
    @bindings.add("pagedown")
    def scroll(event):
        size = event.app.output.get_size()
        key = event.key_sequence[-1].key
        if key == "pageup":
            screen.scroll = max(0, screen.scroll - 5)
            return
        wide = wide_view(size.columns, size.rows)
        view = "timeline" if wide and screen.view == "route" else screen.view
        width = max(1, size.columns - (68 if wide else 1))
        room = size.rows - (3 if wide else 3 + compact_list_height(size.rows - 2))
        rows = detail_rows(screen, clock(), view=view, tick=monotonic(), width=width)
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
        refresh_interval=0.25,
        input=input,
        output=output,
    )

    def start():
        app.create_background_task(poll(screen, source, refresh, app.invalidate, interval, clock))

    return app, start
