import json
import shutil
import tempfile
import unittest
from calendar import monthrange
from datetime import date
from pathlib import Path
from typing import get_args

import pymupdf
from pydantic import ValidationError

from models import (
    LCLS,
    PDF_ROOT,
    Beam,
    CalendarName,
    Endstation,
    Grid,
    Instrument,
    Shift,
)
from sources import (
    Color,
    Listing,
    Word,
    page_words,
    parse_grid,
    parse_months,
    parse_schedules,
    pinned_pdfs,
)

URL = PDF_ROOT + "2026-11/example.pdf"
LEFT = 100.0
DAY_WIDTH = 25.0
LINE = 12.0
RED = (1.0, 0.0, 0.0)
DARK_RED = (0.6, 0.0, 0.0)
BLUE = (0.0, 0.0, 1.0)
GREEN = (0.0, 0.6, 0.0)
YELLOW = (1.0, 1.0, 0.0)
GRAY = (0.5, 0.5, 0.5)
WHITE = (1.0, 1.0, 1.0)
NC, SC, UED = Beam.LCLS_NC, Beam.LCLS_SC, Beam.MEV_UED
DAY, NIGHT = Shift.DAY, Shift.NIGHT


class Sheet:
    """Draws a schedule page the way the LCLS PDFs lay it out."""

    def __init__(self) -> None:
        self.doc = pymupdf.open()
        self.page = self.doc.new_page(width=LEFT + 32 * DAY_WIDTH, height=800)
        self.top = 30.0

    def month(
        self, first: date, rows: list[str], printed: dict[int, str] | None = None
    ) -> list[float]:
        top = self.top
        self.page.insert_text((20, top), f"{first.month}/1/{first.year}", fontsize=7)
        for day in range(1, monthrange(first.year, first.month)[1] + 1):
            text = (printed or {}).get(day, str(day))
            width = pymupdf.get_text_length(text, fontsize=7)
            x = LEFT + (day - 0.5) * DAY_WIDTH - width / 2
            self.page.insert_text((x, top), text, fontsize=7)
        # Weekdays fill the line below the days.
        baselines = [top + (i + 2) * LINE for i in range(len(rows))]
        for baseline, label in zip(baselines, rows):
            self.page.insert_text((20, baseline), label, fontsize=7)
        self.top = baselines[-1] + 3 * LINE
        return baselines

    def bar(
        self, baseline: float, first: int, last: int, color: Color, *labels
    ) -> None:
        left = LEFT + (first - 1) * DAY_WIDTH
        rect = pymupdf.Rect(left, baseline - 8, LEFT + last * DAY_WIDTH, baseline + 2)
        self.page.draw_rect(rect, color=None, fill=color)
        for day, text in labels:
            x = LEFT + (day - 1) * DAY_WIDTH + 1
            self.page.insert_text((x, baseline), text, fontsize=5)

    def legend(self, swatches: dict[str, Color]) -> None:
        for i, (text, color) in enumerate(swatches.items()):
            left = LEFT + i * 60
            rect = pymupdf.Rect(left, self.top, left + 55, self.top + LINE)
            self.page.draw_rect(rect, color=None, fill=color)
            self.page.insert_text((rect.x0 + 2, rect.y1 - 3), text, fontsize=7)

    def pdf(self) -> bytes:
        data = self.doc.tobytes()
        self.doc.close()
        return data


# The page labels TMO-NC as "TMO NC".
HUTCHES = [(name.replace("-", " "), name.lower()) for name in get_args(CalendarName)]


def schedules_page(pdfs: list[str], hutches: list[tuple[str, str]]) -> str:
    def items(calendars: list[tuple[str, str]]) -> str:
        feed = "https://calendar.google.com/calendar/ical/{}%40group.calendar.google.com/public/basic.ics"
        return "".join(
            f'<li><a href="{feed.format(source)}">{label}</a></li>'
            for label, source in calendars
        )

    runs = "".join(f'<p><a href="{href}"><strong>Run</strong></a></p>' for href in pdfs)
    return (
        f"<div>{runs}</div>"
        f'<h3 class="h5"> MD Activities </h3><ul>{items([("XRT", "machine")])}</ul>'
        f'<h3 class="h5"> Hutch Experiment Schedules </h3><ul>{items(hutches)}</ul>'
        f'<h3 class="h5"> Hutch Activities Calendars </h3><ul>{items([("MFX", "activities")])}</ul>'
    )


def september(day: int) -> date:
    return date(2026, 9, day)


def slots(grid: Grid) -> list[tuple]:
    return [
        (
            s.first_day,
            s.last_day,
            s.beam,
            s.shift,
            s.instrument,
            s.endstation,
            s.proposal_id,
            s.activity,
        )
        for s in grid.slots
    ]


def words(data: bytes) -> list[Word]:
    with pymupdf.open(stream=data, filetype="pdf") as document:
        return page_words(document[0])


class SchedulesPageTests(unittest.TestCase):
    def test_page_names_the_newest_run_its_pdf_and_hutch_calendars(self):
        page = schedules_page(
            [
                PDF_ROOT + "2026-11/LCLS_Run27_Schedule-v4.pdf",
                "/sites/default/files/2027-04/LCLS_Run28_Schedule-v1.pdf?cb=02b85f8a",
                PDF_ROOT + "2026-09/MeV-UED%20Run%207%20Schedule-v2.pdf?cb=02b85f8a",
                PDF_ROOT + "2026-08/long-range%20operating%20schedule.pdf",
                "/sites/default/files/2026-01/LCLS_Run26_PRP.pdf",
                PDF_ROOT + "2023-12/LCLS%20Strategic%20Plan%202023-2028.pdf",
            ],
            HUTCHES[::-1],
        )
        listing = parse_schedules(page)
        names = get_args(CalendarName)
        self.assertEqual(
            listing,
            Listing("run28", "2027-04/LCLS_Run28_Schedule-v1.pdf", {name: name.lower() for name in names}),
        )  # fmt: skip
        # Calendar order follows CalendarName, not the page.
        self.assertEqual(list(listing.calendars), list(names))

    def test_page_without_one_clear_pdf_or_exactly_the_hutches_fails(self):
        run28 = [PDF_ROOT + "2027-04/LCLS_Run28_Schedule-v1.pdf"]
        without_mfx = [(label, source) for label, source in HUTCHES if label != "MFX"]
        for pdfs, hutches, message in [
            ([], HUTCHES, "No schedule PDF"),
            ([*run28, run28[0].replace("v1", "v2")], HUTCHES, "Several Run 28"),
            ([*run28, run28[0].replace("v1", "v1.1")], HUTCHES, "Unreadable run sch"),
            (run28, [*HUTCHES, ("New Hutch", "new")], "Unknown hutch"),
            (run28, without_mfx, r"Missing hutch calendars: \['MFX'\]"),
            (run28, [*HUTCHES, ("MFX", "other")], "Several MFX calendars"),
            (run28, [*HUTCHES, ("New Hutch", "a@b")], "Unreadable New-Hutch calendar"),
        ]:
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(ValueError, message),
            ):
                parse_schedules(schedules_page(pdfs, hutches))


class GridTests(unittest.TestCase):
    def test_bars_become_slots_by_color_and_label(self):
        sheet = Sheet()
        day, night = sheet.month(date(2026, 9, 1), ["Day", "Night"])
        sheet.bar(day, 1, 30, WHITE)
        # Names trail proposals; IH starts a cell.
        sheet.bar(day, 1, 3, RED, (1, "1012510 Fromme"), (3, "IH"))
        sheet.bar(day, 5, 6, DARK_RED, (5, "1012511"))
        sheet.bar(day, 8, 8, GREEN, (8, "1012512"))
        sheet.bar(day, 10, 11, GRAY)
        sheet.bar(day, 13, 13, YELLOW, (13, "LX41"))
        sheet.bar(night, 1, 2, BLUE, (1, "1012513"))
        sheet.legend({"MFX": RED, "CXI": BLUE, "chemRIXS": GREEN, "Down": GRAY})
        mfx, rix = Instrument.MFX, Instrument.RIX
        self.assertEqual(
            slots(parse_grid(sheet.pdf(), "run27", URL)),
            [
                (september(1), september(2), NC, DAY, mfx, None, "1012510", None),
                (september(1), september(2), NC, NIGHT, Instrument.CXI, None, "1012513", None),
                (september(3), september(3), NC, DAY, mfx, None, None, "IH"),
                (september(5), september(6), NC, DAY, mfx, None, "1012511", None),
                (september(8), september(8), NC, DAY, rix, Endstation.CHEMRIXS, "1012512", None),
                (september(13), september(13), NC, DAY, None, None, "LX41", None),
            ],
        )  # fmt: skip

    def test_bars_crossing_a_month_join_when_day_one_repeats_or_says_nothing(self):
        sheet = Sheet()
        rows = ["LCLS NC Day", "LCLS NC Day", "LCLS NC Night"]
        first, second, night = sheet.month(date(2026, 9, 1), rows)
        sheet.bar(first, 29, 30, RED, (29, "1012510"))
        sheet.bar(second, 30, 30, BLUE, (30, "1012520"))
        sheet.bar(night, 30, 30, RED, (30, "1012530"))
        first, second, night = sheet.month(date(2026, 10, 1), rows)
        # Lanes are layout; this repeat moved lanes.
        sheet.bar(second, 1, 2, RED, (1, "1012510"))
        sheet.bar(first, 1, 1, BLUE)
        sheet.bar(night, 1, 1, RED, (1, "1012540"))
        sheet.legend({"MFX": RED, "CXI": BLUE})
        grid = parse_grid(sheet.pdf(), "run27", URL)
        self.assertEqual(grid.months, [date(2026, 9, 1), date(2026, 10, 1)])
        self.assertEqual(
            [(s.first_day, s.last_day, s.shift, s.proposal_id) for s in grid.slots],
            [
                (date(2026, 9, 29), date(2026, 10, 2), DAY, "1012510"),
                (date(2026, 9, 30), date(2026, 10, 1), DAY, "1012520"),
                (date(2026, 9, 30), date(2026, 9, 30), NIGHT, "1012530"),
                (date(2026, 10, 1), date(2026, 10, 1), NIGHT, "1012540"),
            ],
        )

    def test_months_are_written_as_iso_months(self):
        sheet = Sheet()
        (day,) = sheet.month(date(2026, 9, 1), ["Day"])
        sheet.bar(day, 1, 1, RED, (1, "1012510"))
        raw = json.loads(parse_grid(sheet.pdf(), "run27", URL).model_dump_json())
        self.assertEqual(raw["months"], ["2026-09"])
        for month in ["2026-09-01", "2026-13", "2026-9"]:
            with (
                self.subTest(month=month),
                self.assertRaisesRegex(ValidationError, "months"),
            ):
                Grid.model_validate_json(json.dumps(raw | {"months": [month]}))
        with self.assertRaisesRegex(ValidationError, "months"):
            Grid.model_validate(
                Grid.model_validate_json(json.dumps(raw)).model_dump()
                | {"months": [date(2026, 9, 2)]}
            )

    def test_day_columns_follow_header_positions_and_later_pages_are_skipped(self):
        sheet = Sheet()
        day, ued = sheet.month(
            date(2018, 6, 1), ["Day", "MeV-UED Day"], printed={23: "15"}
        )
        sheet.bar(day, 23, 23, RED, (23, "LX35"))
        sheet.bar(ued, 23, 23, BLUE, (23, "LX36"))
        sheet.legend({"MFX": RED, "UED": BLUE})
        sheet.doc.new_page().insert_text((20, 30), "LX37")
        june = date(2018, 6, 23)
        self.assertEqual(
            slots(parse_grid(sheet.pdf(), "run16", URL)),
            [
                (june, june, NC, DAY, Instrument.MFX, None, "LX35", None),
                (june, june, UED, DAY, Instrument.UED, None, "LX36", None),
            ],
        )

    def test_rows_name_beam_and_shift_and_skip_the_shift_times_box(self):
        sheet = Sheet()
        labels = ["LCLS SC Day", "LCLS NC Day", "UED Day", "LCLS SC Night", "Night"]
        sheet.month(date(2026, 9, 1), labels)
        # Runs 12-17 print shift times here.
        sheet.page.insert_text((20, sheet.top + 40), "Day", fontsize=7)
        sheet.page.insert_text((20, sheet.top + 52), "Night", fontsize=7)
        (month,) = parse_months(words(sheet.pdf()))
        self.assertEqual(
            [(row.beam, row.shift) for row in month.rows],
            [(SC, DAY), (NC, DAY), (UED, DAY), (SC, NIGHT), (NC, NIGHT)],
        )

    def test_grid_rejects_missing_headers_and_shifts(self):
        def word(x: float, text: str) -> Word:
            return Word(pymupdf.Rect(x, 30, x + 5, 37), text)

        header = [word(20, "9/1/2026")]
        days = [word(80 + day * 20, str(day)) for day in range(1, 31)]
        for page, message in [
            ([], "No monthly schedule headers"),
            (header + days[:-1], "Incomplete day header"),
            (header + days, "Missing shift rows"),
        ]:
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(ValueError, message),
            ):
                parse_months(page)


class PinnedPdfTests(unittest.TestCase):
    def test_every_run_rebuilds_from_its_latest_pin(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            shutil.copytree(LCLS / "grids", directory / "grids")
            shutil.copy(LCLS / "history.json", directory)
            active = json.loads((LCLS / "active.json").read_bytes())
            # Run 28 took over, so only Run 27's grid still pins it.
            pdf = "2027-04/LCLS_Run28_Schedule-v1.pdf"
            active |= {"cycle": "run28", "pdf": pdf}
            (directory / "active.json").write_text(json.dumps(active))
            pins = pinned_pdfs(directory)
        grid = json.loads((LCLS / "grids/run27.json").read_bytes())
        self.assertEqual(PDF_ROOT + pins["run27"].pdf, grid["source"]["schedule"])
        self.assertEqual(pins["run28"].pdf, pdf)
        self.assertEqual(len(pins), 17)


if __name__ == "__main__":
    unittest.main()
