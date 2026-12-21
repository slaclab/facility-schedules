import colorsys
import re
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from http import HTTPStatus
from itertools import pairwise
from math import dist
from pathlib import Path
from typing import get_args
from urllib.parse import unquote, urljoin, urlsplit

import pymupdf
import urllib3
from pydantic import BaseModel

from models import (
    LCLS,
    PDF_ROOT,
    ActiveConfig,
    Beam,
    CalendarName,
    Endstation,
    Grid,
    GridSlot,
    GridSource,
    HistoryConfig,
    Instrument,
    ScheduleSource,
    Shift,
)

HEADER_TOLERANCE = 1
PROPOSAL = re.compile(
    r"(?<![A-Z0-9])(?:\d{7}|[LXP]-?\d{5}|[LXP]\d{3}|L[A-Z]\d{2})(?![A-Z0-9])",
    re.ASCII | re.IGNORECASE,
)
# Grid labels touch their neighbors: "LW07X392", "D1019223".
GLUED_PROPOSAL = re.compile(
    r"(?<!\d)\d{7}(?!\d)|[LXP]-?\d{5}(?!\d)|[LXPU]\d{3}(?!\d)|L[A-Z]\d{2}(?!\d)",
    re.ASCII,
)
WHITE = (1.0, 1.0, 1.0)
# Gap, in days, that separates a new label from a name.
LABEL_GAP = 0.25
# Bars use shades of legend colors; hue survives shading.
HUE_TOLERANCE = 10 / 360

SCHEDULES = "https://lcls.slac.stanford.edu/schedules"
# Run 27's is 2026-11/LCLS_Run27_Schedule-v4.pdf.
SCHEDULE_PDF = re.compile(
    r"[0-9]{4}-[0-9]{2}/LCLS_Run([0-9]+)_Schedule[A-Za-z0-9_-]*\.pdf"
)
CALENDAR_FEED = re.compile(
    r"https://(?:calendar|www)\.google\.com/calendar/ical/([A-Za-z0-9_-]+)"
    r"%40group\.calendar\.google\.com/public/basic\.ics"
)
EXPERIMENT_CALENDARS = "Hutch Experiment Schedules"
HEADING = re.compile(r"h[1-6]")

Color = tuple[float, ...]
Found = tuple[Instrument, Endstation | None]


def download(url: str, label: str, content_type: str) -> bytes:
    response = urllib3.request(
        "GET",
        url,
        timeout=urllib3.Timeout(connect=10, read=30),
        retries=urllib3.Retry(
            total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504)
        ),
    )
    if response.status != HTTPStatus.OK:
        raise RuntimeError(f"{label}: HTTP {response.status}")
    if response.headers.get("Content-Type", "").split(";")[0].lower() != content_type:
        raise ValueError(f"{label}: expected {content_type}")
    return response.data


def save(path: Path, model: BaseModel) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(model.model_dump_json(indent=2) + "\n")
    temporary.replace(path)


@dataclass
class Link:
    heading: str
    href: str
    text: str


class PageLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[Link] = []
        self.heading = ""
        self.title: list[str] | None = None
        self.anchor: Link | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if HEADING.fullmatch(tag):
            self.title = []
        elif tag == "a":
            self.anchor = Link(self.heading, dict(attrs).get("href") or "", "")

    def handle_endtag(self, tag: str) -> None:
        if HEADING.fullmatch(tag) and self.title is not None:
            self.heading = " ".join("".join(self.title).split())
            self.title = None
        elif tag == "a" and self.anchor:
            self.anchor.text = " ".join(self.anchor.text.split())
            self.links.append(self.anchor)
            self.anchor = None

    def handle_data(self, data: str) -> None:
        if self.title is not None:
            self.title.append(data)
        if self.anchor:
            self.anchor.text += data


@dataclass
class Listing:
    cycle: str
    pdf: str
    calendars: dict[CalendarName, str]


def parse_schedules(page: str) -> Listing:
    parser = PageLinks()
    parser.feed(page)
    pdfs: dict[int, set[str]] = defaultdict(set)
    calendars = {}
    for link in parser.links:
        # Some links end in a cache key: "?cb=02b85f8a".
        url = urlsplit(urljoin(SCHEDULES, link.href))._replace(query="", fragment="")
        path = unquote(url.geturl()).removeprefix(PDF_ROOT)
        name = path.rsplit("/", 1)[-1].lower()
        if match := SCHEDULE_PDF.fullmatch(path):
            pdfs[int(match[1])].add(path)
        elif name.endswith(".pdf") and all(w in name for w in ("lcls", "run", "sched")):
            raise ValueError(f"Unreadable run schedule PDF name: {path}")
        if link.heading == EXPERIMENT_CALENDARS:
            name = link.text.replace(" ", "-")
            feed = CALENDAR_FEED.fullmatch(link.href)
            if not feed:
                raise ValueError(f"Unreadable {name} calendar link")
            if calendars.setdefault(name, feed[1]) != feed[1]:
                raise ValueError(f"Several {name} calendars")
    if not pdfs:
        raise ValueError("No schedule PDF on the schedules page")
    # The next run's PDF appears early.
    run = max(pdfs)
    if len(pdfs[run]) > 1:
        raise ValueError(f"Several Run {run} schedule PDFs")
    names = get_args(CalendarName)
    unknown = calendars.keys() - set(names)
    if unknown:
        raise ValueError(f"Unknown hutch calendars: {sorted(unknown)}")
    # A new run has no snapshot to catch a lost calendar.
    missing = set(names) - calendars.keys()
    if missing:
        raise ValueError(f"Missing hutch calendars: {sorted(missing)}")
    (pdf,) = pdfs[run]
    return Listing(f"run{run}", pdf, {name: calendars[name] for name in names})


def proposal_number(text: str) -> str | None:
    # UED numbers like U110 never reach calendar titles.
    if PROPOSAL.fullmatch(text) or re.fullmatch(r"U\d{3}", text):
        return text.upper().replace("-", "")
    return None


def legend_instrument(text: str) -> Found | None:
    code = text.lower()
    if code in Endstation:
        return Instrument.RIX, Endstation(code)
    # Run 19's legend names the instrument by its technique.
    if code == "rixs":
        return Instrument.RIX, None
    if code in Instrument:
        return Instrument(code), None
    # MD, Down, Startup and Safety Pause mark the machine.
    return None


def hue_distance(a: Color, b: Color) -> float | None:
    (hue_a, saturation_a, _), (hue_b, saturation_b, _) = (
        colorsys.rgb_to_hsv(*a),
        colorsys.rgb_to_hsv(*b),
    )
    if min(saturation_a, saturation_b) < 0.1:
        return None
    gap = abs(hue_a - hue_b)
    return min(gap, 1 - gap)


def match_color(color: Color, legend: dict[Color, Found]) -> Found | None:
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


def page_fills(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, Color]]:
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
    if not headers:
        raise ValueError("No monthly schedule headers")
    months = []
    for (top, first), (bottom, _) in pairwise([*headers, (float("inf"), None)]):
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
        text = word.text.upper()
        pieces = list(GLUED_PROPOSAL.finditer(text))
        for piece in pieces:
            x = word.rect.x0 + word.rect.width * piece.start() / len(text)
            labels.append(Label(x, piece.group().replace("-", ""), None))
        activity = word.text.strip("(),.:*")
        # Names follow their proposal; activities start a cell.
        if (
            not pieces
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


def month_segments(
    month: Month, words: list[Word], fills: list[tuple[pymupdf.Rect, Color]]
) -> list[Segment]:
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
    words: list[Word], fills: list[tuple[pymupdf.Rect, Color]], below: float
) -> dict[Color, Found]:
    legend = {}
    for rect, color in fills:
        if rect.y0 < below:
            continue
        inside = [w.text for w in words if rect.contains(w.middle)]
        if len(inside) == 1 and (found := legend_instrument(inside[0])):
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


def parse_grid(data: bytes, cycle: str, url: str) -> Grid:
    with pymupdf.open(stream=data, filetype="pdf") as document:
        words = page_words(document[0])
        fills = page_fills(document[0])
    months = parse_months(words)
    segments = [s for month in months for s in month_segments(month, words, fills)]
    legend = parse_legend(words, fills, max(m.rows[-1].bottom for m in months))
    slots = []
    for segment in join_wraps(segments):
        instrument, endstation = match_color(segment.color, legend) or (None, None)
        label = segment.label
        if instrument is None and label is None:
            continue
        slots.append(
            GridSlot(
                beam=segment.row.beam,
                shift=segment.row.shift,
                instrument=instrument,
                endstation=endstation,
                proposal_id=label and label.proposal_id,
                activity=label and label.activity,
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


def fetch_grid(cycle: str, source: GridSource) -> Grid:
    url = PDF_ROOT + source.pdf
    grid = parse_grid(download(url, cycle, "application/pdf"), cycle, url)
    if not any(slot.proposal_id for slot in grid.slots):
        raise ValueError(f"{cycle}: no proposals in the grid")
    return grid


def pinned_pdfs(directory: Path) -> dict[str, GridSource]:
    """Every run's PDF; a finished run's grid keeps the last one it used."""
    grids = [
        Grid.model_validate_json(path.read_bytes())
        for path in (directory / "grids").glob("run*.json")
    ]
    pins = {
        grid.cycle: GridSource(pdf=grid.source.schedule.removeprefix(PDF_ROOT))
        for grid in grids
    }
    history = HistoryConfig.model_validate_json(
        (directory / "history.json").read_bytes()
    )
    active = ActiveConfig.model_validate_json((directory / "active.json").read_bytes())
    return pins | history.cycles | {active.cycle: active}


def main() -> None:
    directory = LCLS / "grids"
    directory.mkdir(exist_ok=True)
    for cycle, source in pinned_pdfs(LCLS).items():
        grid = fetch_grid(cycle, source)
        save(directory / f"{cycle}.json", grid)
        print(f"{cycle}: {len(grid.slots)} slots")


if __name__ == "__main__":
    main()
