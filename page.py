import re
from collections import defaultdict
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import get_args
from urllib.parse import unquote, urljoin, urlsplit

from models import PDF_ROOT, CalendarName, Cycle, PdfSource
from web import download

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
    cycle: Cycle
    source: PdfSource
    calendars: dict[CalendarName, str]


def parse_schedules(page: str) -> Listing:
    parser = PageLinks()
    parser.feed(page)
    pdfs: dict[int, set[str]] = defaultdict(set)
    calendars: dict[str, str] = {}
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
    if len(set(calendars.values())) != len(calendars):
        raise ValueError("Two hutches share a calendar")
    (pdf,) = pdfs[run]
    return Listing(
        f"run{run}", PdfSource(pdf=pdf), {name: calendars[name] for name in names}
    )


def fetch_listing() -> Listing:
    page = download(SCHEDULES, "schedules page", "text/html").decode()
    return parse_schedules(page)
