import colorsys
import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise
from math import dist

import pymupdf

from models import (
    HAND_READ,
    Beam,
    Cycle,
    Grid,
    GridSlot,
    Instrument,
    ScheduleSource,
    Shift,
    Station,
    station,
)
from proposals import glued_proposals
from store import Archive
from web import download

HEADER_TOLERANCE = 1
WHITE = (1.0, 1.0, 1.0)
# Gap, in days, that separates a new label from a name.
LABEL_GAP = 0.25
# Bars use shades of legend colors; hue survives shading.
HUE_TOLERANCE = 10 / 360
# Run 18 tints empty cells; every channel of a tint is at least this light.
PALE = 0.6


Color = tuple[float, ...]
Fill = tuple[pymupdf.Rect, Color]

# Run 18 prints no legend. These are the instruments its roster gives for
# the proposals on each color.
RUN_18_LEGEND: dict[Color, Station] = {
    (0.0, 0.4, 1.0): Station(Instrument.TMO),
    (0.0, 0.4, 0.0): Station(Instrument.XPP),
    (0.44, 0.19, 0.63): Station(Instrument.XCS),
    (1.0, 0.6, 0.0): Station(Instrument.MFX),
    (1.0, 0.0, 0.0): Station(Instrument.CXI),
    (0.8, 0.6, 0.0): Station(Instrument.MEC),
}


def hue_distance(a: Color, b: Color) -> float | None:
    (hue_a, saturation_a, _), (hue_b, saturation_b, _) = (
        colorsys.rgb_to_hsv(*a),
        colorsys.rgb_to_hsv(*b),
    )
    if min(saturation_a, saturation_b) < 0.1:
        return None
    gap = abs(hue_a - hue_b)
    return min(gap, 1 - gap)


def match_color(color: Color, legend: dict[Color, Station]) -> Station | None:
    if color in legend:
        return legend[color]
    near = [
        (dist(color, swatch), found)
        for swatch, found in legend.items()
        if (gap := hue_distance(color, swatch)) is not None and gap <= HUE_TOLERANCE
    ]
    return min(near, key=lambda pair: pair[0])[1] if near else None


@dataclass(frozen=True)
class Word:
    rect: pymupdf.Rect
    text: str

    @property
    def middle(self) -> pymupdf.Point:
        return (self.rect.tl + self.rect.br) / 2


@dataclass(frozen=True)
class Row:
    beam: Beam
    shift: Shift
    top: float
    bottom: float


@dataclass(frozen=True)
class Month:
    first: date
    left: float
    width: float
    rows: list[Row]

    @property
    def days(self) -> int:
        return monthrange(self.first.year, self.first.month)[1]

    def day(self, x: float) -> int:
        return min(max(int((x - self.left) / self.width) + 1, 1), self.days)


@dataclass(frozen=True)
class Label:
    x: float
    proposal_id: str | None
    activity: str | None


@dataclass
class Segment:
    row: Row
    color: Color
    first: date
    last: date
    label: Label | None


def page_words(page: pymupdf.Page) -> list[Word]:
    return [Word(pymupdf.Rect(w[:4]), w[4]) for w in page.get_text("words")]


def page_fills(page: pymupdf.Page) -> list[Fill]:
    return [
        (d["rect"], tuple(round(c, 2) for c in d["fill"]))
        for d in page.get_drawings()
        if d.get("fill") and d["rect"].width > 1.5 and d["rect"].height > 1.5
    ]


def parse_rows(words: list[Word], left: float, top: float, bottom: float) -> list[Row]:
    lines: list[list[Word]] = []
    for word in sorted(words, key=lambda w: (w.middle.y, w.rect.x0)):
        if not (top < word.middle.y < bottom and word.rect.x1 <= left):
            continue
        if lines and abs(lines[-1][0].middle.y - word.middle.y) < 1.5:
            lines[-1].append(word)
        else:
            lines.append([word])
    labelled = [line for line in lines if line[-1].text.lower() in Shift]
    if not labelled:
        return []
    gaps = [b[0].middle.y - a[0].middle.y for a, b in pairwise(labelled)]
    # Rows sit evenly spaced; a wide gap ends the month.
    if gaps:
        count = next((i for i, gap in enumerate(gaps) if gap > 2 * gaps[0]), None)
        labelled = labelled[: None if count is None else count + 1]
        gaps = gaps[: len(labelled) - 1]
    spacing = min(gaps) if gaps else 2 * labelled[0][0].rect.height
    rows = []
    for line in labelled:
        texts = {word.text.upper() for word in line}
        if "SC" in texts:
            beam = Beam.LCLS_SC
        elif any("UED" in text for text in texts):
            beam = Beam.MEV_UED
        else:
            beam = Beam.LCLS_NC
        center = line[0].middle.y
        rows.append(
            Row(
                beam,
                Shift(line[-1].text.lower()),
                center - spacing / 2,
                center + spacing / 2,
            )
        )
    return rows


def parse_months(words: list[Word]) -> list[Month]:
    headers = sorted(
        (word.rect.y0, datetime.strptime(word.text, "%m/%d/%Y").date())
        for word in words
        if re.fullmatch(r"\d+/1/\d{4}", word.text)
    )
    bottoms = [*(top for top, _ in headers[1:]), float("inf")]
    if not headers:
        raise ValueError("No monthly schedule headers")
    months = []
    for (top, first), bottom in zip(headers, bottoms, strict=True):
        centers = sorted(
            word.middle.x
            for word in words
            if abs(word.rect.y0 - top) < HEADER_TOLERANCE
            and word.text.isdecimal()
            and 1 <= int(word.text) <= 31
        )
        if len(centers) != monthrange(first.year, first.month)[1]:
            raise ValueError(f"Incomplete day header for {first}")
        width = (centers[-1] - centers[0]) / (len(centers) - 1)
        left = centers[0] - width / 2
        rows = parse_rows(words, left, top + HEADER_TOLERANCE, bottom)
        if not rows:
            raise ValueError(f"Missing shift rows for {first}")
        months.append(Month(first, left, width, rows))
    return months


def row_labels(words: list[Word], width: float) -> list[Label]:
    labels = []
    end = None
    for word in sorted(words, key=lambda w: w.rect.x0):
        proposals = glued_proposals(word.text)
        for position, proposal in proposals:
            x = word.rect.x0 + word.rect.width * position / len(word.text)
            labels.append(Label(x, proposal, None))
        activity = word.text.strip("(),.:*")
        # Names follow their proposal; activities start a cell.
        if (
            not proposals
            and activity
            and (end is None or word.rect.x0 - end > LABEL_GAP * width)
        ):
            labels.append(Label(word.rect.x0, None, activity))
        end = word.rect.x1
    return labels


def split_bar(
    month: Month, row: Row, rect: pymupdf.Rect, color: Color, labels: list[Label]
) -> list[Segment]:
    first = month.day(rect.x0 + month.width / 2)
    last = month.day(rect.x1 - month.width / 2)
    starts: list[tuple[int, Label | None]] = [
        (month.day(label.x + 0.5), label)
        for label in labels
        if rect.x0 - 1 <= label.x < rect.x1
    ]
    if not starts or starts[0][0] > first:
        starts.insert(0, (first, None))
    segments = []
    for (begin, label), (end, _) in pairwise([*starts, (last + 1, None)]):
        if end > begin:
            segments.append(
                Segment(
                    row,
                    color,
                    month.first.replace(day=begin),
                    month.first.replace(day=end - 1),
                    label,
                )
            )
    return segments


def month_segments(month: Month, words: list[Word], fills: list[Fill]) -> list[Segment]:
    segments = []
    for row in month.rows:
        inside = [
            w
            for w in words
            if row.top < w.middle.y < row.bottom and w.rect.x0 >= month.left - 1
        ]
        labels = row_labels(inside, month.width)
        for rect, color in fills:
            middle = (rect.y0 + rect.y1) / 2
            if (
                color == WHITE
                or rect.width < month.width / 2
                or not row.top < middle < row.bottom
                or rect.height > 1.5 * (row.bottom - row.top)
                or rect.x0 < month.left - 1
            ):
                continue
            segments += split_bar(month, row, rect, color, labels)
    return segments


def parse_legend(
    words: list[Word], fills: list[Fill], below: float
) -> dict[Color, Station]:
    legend = {}
    for rect, color in fills:
        if rect.y0 < below:
            continue
        inside = [w.text for w in words if rect.contains(w.middle)]
        # MD, Down, Startup and Safety Pause mark the machine.
        if len(inside) == 1 and (found := station(inside[0])):
            legend[color] = found
    return legend


def same_label(a: Label | None, b: Label | None) -> bool:
    return (a and (a.proposal_id, a.activity)) == (b and (b.proposal_id, b.activity))


def join_wraps(segments: list[Segment]) -> list[Segment]:
    # A bar ending a month continues on day 1 when it keeps its
    # color, beam and shift and repeats its label or prints none.
    joined: list[Segment] = []
    for segment in sorted(segments, key=lambda s: s.first):
        earlier = next(
            (
                e
                for e in joined
                if segment.first.day == 1
                and e.last == segment.first - timedelta(days=1)
                and (e.row.beam, e.row.shift, e.color)
                == (segment.row.beam, segment.row.shift, segment.color)
                and (segment.label is None or same_label(e.label, segment.label))
            ),
            None,
        )
        if earlier is None:
            joined.append(segment)
        else:
            earlier.last = segment.last
    return joined


def parse_grid(data: bytes, cycle: Cycle, url: str) -> Grid:
    with pymupdf.open(stream=data, filetype="pdf") as document:
        words = page_words(document[0])
        fills = page_fills(document[0])
    months = parse_months(words)
    segments = [s for month in months for s in month_segments(month, words, fills)]
    if cycle == "run18":
        legend = RUN_18_LEGEND
    else:
        legend = parse_legend(words, fills, max(m.rows[-1].bottom for m in months))
    slots = []
    for segment in join_wraps(segments):
        found = match_color(segment.color, legend)
        label = segment.label
        if label is None and (found is None or min(segment.color) >= PALE):
            continue
        instrument, endstation = found or Station(None)
        slots.append(
            GridSlot(
                beam=segment.row.beam,
                shift=segment.row.shift,
                instrument=instrument,
                endstation=endstation,
                proposal_id=label.proposal_id if label else None,
                activity=label.activity if label else None,
                first_day=segment.first,
                last_day=segment.last,
            )
        )
    slots.sort(key=lambda s: (s.first_day, s.beam, s.shift, s.last_day))
    return Grid(
        schema_version=1,
        facility="lcls",
        cycle=cycle,
        source=ScheduleSource(schedule=url),
        months=[month.first for month in months],
        slots=slots,
    )


def fetch_grid(cycle: Cycle, url: str) -> Grid:
    grid = parse_grid(download(url, cycle, "application/pdf"), cycle, url)
    if not any(slot.proposal_id for slot in grid.slots):
        raise ValueError(f"{cycle}: no proposals in the grid")
    return grid


def pinned_pdfs(archive: Archive) -> dict[Cycle, str]:
    """PDF URLs of the runs a rebuild can parse.

    A changed pin in history.json replaces the grid's.
    """
    pins = {
        grid.cycle: grid.source.schedule
        for grid in archive.grids.all()
        if grid.cycle not in HAND_READ
    }
    history = archive.history.read().cycles
    return pins | {cycle: source.url for cycle, source in history.items()}


def main() -> None:
    archive = Archive()
    for cycle, url in pinned_pdfs(archive).items():
        grid = fetch_grid(cycle, url)
        archive.grids.save(grid)
        print(f"{cycle}: {len(grid.slots)} slots")


if __name__ == "__main__":
    main()
