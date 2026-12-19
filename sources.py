import re
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from http import HTTPStatus

import pymupdf
import urllib3

from models import PDF_ROOT, GridSource

HEADER_TOLERANCE = 1
UED_TOLERANCE = 1.4
SHIFT_TOLERANCE = 1.5
COLUMN_FRACTION = 0.36
PROPOSAL = re.compile(
    r"(?<![A-Z0-9])(?:\d{7}|[LXP]-?\d{5}|[LXP]\d{3}|L[A-Z]\d{2})(?![A-Z0-9])",
    re.ASCII | re.IGNORECASE,
)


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


@dataclass
class Grid:
    months: set[date]
    pairs: dict[tuple[date, str], set[str]]
    url: str


def parse_grid(words: list[tuple[float, float, str]], url: str) -> Grid:
    headers = sorted(
        (y, datetime.strptime(text, "%m/%d/%Y").date())
        for _, y, text in words
        if re.fullmatch(r"\d+/1/\d{4}", text)
    )
    if not headers:
        raise ValueError("No monthly schedule headers")
    pairs = defaultdict(set)
    for i, (top, month) in enumerate(headers):
        bottom = headers[i + 1][0] if i + 1 < len(headers) else float("inf")
        # June 2018 prints 15 twice. Use position.
        columns = sorted(
            x
            for x, y, text in words
            if abs(y - top) < HEADER_TOLERANCE
            and text.isdecimal()
            and 1 <= int(text) <= 31
        )
        if len(columns) != monthrange(month.year, month.month)[1]:
            raise ValueError(f"Incomplete day header for {month}")
        # PDF labels drift within their cells.
        tolerance = COLUMN_FRACTION * (columns[1] - columns[0])
        block = [(x, y, text) for x, y, text in words if top < y < bottom]
        rows = [
            (y, text)
            for x, y, text in block
            if x < columns[0] and text in ("DAY", "NIGHT")
        ]
        ued = [
            y for x, y, text in block if x < columns[0] and text in ("UED", "MEV-UED")
        ]
        if not rows:
            raise ValueError(f"Missing shift rows for {month}")
        for x, y, text in block:
            if not PROPOSAL.fullmatch(text) or any(
                abs(y - u) < UED_TOLERANCE for u in ued
            ):
                continue
            row, shift = min(rows, key=lambda r: abs(y - r[0]))
            day, column = min(enumerate(columns, 1), key=lambda col: abs(x - col[1]))
            if abs(y - row) <= SHIFT_TOLERANCE and abs(x - column) <= tolerance:
                pairs[month.replace(day=day), text.replace("-", "")].add(shift)
    return Grid({month for _, month in headers}, dict(pairs), url)


def fetch_grid(cycle: str, source: GridSource) -> Grid:
    url = PDF_ROOT + source.pdf
    data = download(url, cycle, "application/pdf")
    with pymupdf.open(stream=data, filetype="pdf") as document:
        words = [
            ((x + right) / 2, (y + bottom) / 2, text.strip("(),.:*").upper())
            for x, y, right, bottom, text, *_ in document[0].get_text("words")
        ]
    grid = parse_grid(words, url)
    if len(grid.pairs) != source.pairs:
        raise ValueError(
            f"{cycle}: expected {source.pairs} PDF pairs, found {len(grid.pairs)}"
        )
    return grid
