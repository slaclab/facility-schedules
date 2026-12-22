import unittest
from typing import get_args

from models import PDF_ROOT, CalendarName, PdfSource
from page import Listing, parse_schedules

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
            Listing(
                "run28",
                PdfSource(pdf="2027-04/LCLS_Run28_Schedule-v1.pdf"),
                {name: name.lower() for name in names},
            ),
        )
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
            (run28, [*without_mfx, ("MFX", dict(HUTCHES)["XPP"])], "Two hutches share"),
            (run28, [*HUTCHES, ("New Hutch", "a@b")], "Unreadable New-Hutch calendar"),
        ]:
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(ValueError, message),
            ):
                parse_schedules(schedules_page(pdfs, hutches))
