"""A stable card layout with separate outbound and return tracks."""

from dataclasses import dataclass
from itertools import groupby

from .transfer import Transfer

W = (-1, 0)
E = (1, 0)
N = (0, -1)
S = (0, 1)
CORNERS = {
    frozenset((N, E)): "└",
    frozenset((N, W)): "┘",
    frozenset((S, E)): "┌",
    frozenset((S, W)): "┐",
}
ARROW = {N: "▲", S: "▼", E: "▶", W: "◀"}
STAGES = ("diagnosis", "remediation", "verification", "executor")
Point = tuple[int, int]


@dataclass(frozen=True)
class Card:
    title: str
    mark: str
    note: str
    active: bool = False


def offset(point, other):
    return other[0] - point[0], other[1] - point[1]


def steps(*corners):
    route = [corners[0]]
    for x, y in corners[1:]:
        start_x, start_y = route[-1]
        magnitude = abs(x - start_x) + abs(y - start_y)
        if magnitude:
            dx, dy = (x - start_x) // magnitude, (y - start_y) // magnitude
            route.extend((start_x + dx * i, start_y + dy * i) for i in range(1, magnitude + 1))
    return route


def spark(path, progress):
    return path[round(progress * (len(path) - 1))]


@dataclass(frozen=True)
class Layout:
    width: int
    height: int
    card_height: int
    cards: dict[str, tuple[int, int, int]]
    tracks: dict[tuple[str, bool], list[Point]]

    @classmethod
    def board(cls, width, dense):
        card_width = min(27, (width - 10) // 3)
        root_width = min(width, 34)
        center_x = width // 2
        root_left = center_x - root_width // 2
        height = 3 if dense else 4
        second = height + 3
        third = second + height + 2
        left = 2
        right = width - card_width - 2
        center = center_x - card_width // 2
        cards = {
            "root": (root_left, 0, root_width),
            "diagnosis": (left, second, card_width),
            "remediation": (center, second, card_width),
            "verification": (right, second, card_width),
            "executor": (center, third, card_width),
        }
        tracks = {}
        for stage, x, direction in (
            ("diagnosis", left + card_width // 2, -1),
            ("verification", right + card_width // 2, 1),
        ):
            anchor = center_x + direction * 11
            outbound_x, inbound_x = x + direction, x - direction
            inbound_anchor = anchor - direction * 3
            tracks[stage, False] = steps(
                (anchor, height), (outbound_x, height), (outbound_x, second - 1)
            )
            tracks[stage, True] = steps(
                (inbound_x, second - 1),
                (inbound_x, height + 1),
                (inbound_anchor, height + 1),
                (inbound_anchor, height),
            )
        tracks["remediation", False] = steps((center_x - 2, height), (center_x - 2, second - 1))
        tracks["remediation", True] = steps((center_x + 2, second - 1), (center_x + 2, height))
        tracks["executor", False] = steps(
            (center_x - 2, second + height), (center_x - 2, third - 1)
        )
        tracks["executor", True] = steps((center_x + 2, third - 1), (center_x + 2, second + height))
        return cls(width, third + height, height, cards, tracks)


class Canvas:
    def __init__(self, width, height):
        self.cells = [
            [("class:graph-grid", "·" if x % 8 == 3 and y % 3 == 2 else " ") for x in range(width)]
            for y in range(height)
        ]

    def put(self, point, text, style):
        x, y = point
        self.cells[y][x : x + len(text)] = [(style, char) for char in text]

    def card(self, x, y, width, height, card):
        border = "class:graph-focus" if card.active else "class:graph-border"
        title = "class:graph-title-active" if card.active else "class:graph-title"
        note_style = {
            "✓": "ok",
            "×": "bad",
            "!": "warn",
            "?": "warn",
            "↺": "warn",
            "›": "active",
        }.get(card.mark, "muted")
        inner = width - 2
        self.put((x, y), "╭" + "─" * inner + "╮", border)
        self.put((x, y + height - 1), "╰" + "─" * inner + "╯", border)
        for row in range(y + 1, y + height - 1):
            self.put((x, row), "│", border)
            self.put((x + width - 1, row), "│", border)
        name = f" {'◆ ' if card.active else ''}{card.title}"
        note = f"{card.mark} {card.note}"
        if height == 3:
            # Compact cards use their status glyph; the activity line carries its meaning.
            name = f" {card.mark} {card.title}"
            if card.active:
                name = f" ◆ {card.title}"
        self.put((x + 1, y + 1), name[:inner].ljust(inner), title)
        if height > 3:
            self.put(
                (x + 1, y + 2),
                (" " + note)[:inner].ljust(inner),
                "class:graph-note class:" + note_style,
            )

    def edge(self, path, style, *, dashed=False, arrow=False):
        for index, point in enumerate(path):
            incoming = offset(point, path[index - 1]) if index else N
            outgoing = (
                offset(point, path[index + 1])
                if index + 1 < len(path)
                else (N if incoming == S else S)
            )
            corner = CORNERS.get(frozenset((incoming, outgoing)))
            vertical = incoming[0] == 0 and outgoing[0] == 0
            symbol = corner or (("┆" if dashed else "│") if vertical else ("┄" if dashed else "─"))
            if arrow and index == len(path) - 1:
                symbol = ARROW[outgoing]
            self.put(point, symbol, style)

    def rows(self):
        return [
            [
                (style, "".join(char for _, char in run))
                for style, run in groupby(row, key=lambda cell: cell[0])
            ]
            for row in self.cells
        ]


def diagram(cards, routes, frame: Transfer | None, progress, *, width, dense):
    span = min(width, 112)
    layout = Layout.board(span, dense)
    canvas = Canvas(span, layout.height)
    for path in layout.tracks.values():
        canvas.edge(path, "class:graph-guide", dashed=True)

    # Repeated events use the same track. Its style reflects whether a direction was recorded.
    drawn = {}
    for route in routes:
        key = route.stage, route.returning
        if key not in drawn or not route.event.inferred:
            drawn[key] = route
    for key, route in drawn.items():
        dashed = route.event.inferred
        canvas.edge(
            layout.tracks[key],
            "class:graph-inferred" if dashed else "class:graph-link",
            dashed=dashed,
            arrow=True,
        )
    if frame:
        path = layout.tracks[frame.stage, frame.returning]
        canvas.edge(path, "class:graph-highlight", arrow=True)
        if progress is not None:
            for delay, glyph in ((0.14, "·"), (0.07, "∙"), (0, "●")):
                canvas.put(spark(path, max(0, progress - delay)), glyph, "class:graph-spark")

    for key, (x, y, card_width) in layout.cards.items():
        canvas.card(x, y, card_width, layout.card_height, cards[key])

    margin = (width - span) // 2
    return [[("class:graph-grid", " " * margin), *row] for row in canvas.rows()]
