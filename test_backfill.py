import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

import pymupdf
from urllib3 import HTTPResponse

from backfill import compare, main
from models import PDF_ROOT, CalendarEvent, GridSource, Instrument, Schedule
from sources import Grid, fetch_grid, parse_grid
from sync import calendar_events
from test_sync import EVENT, SETTINGS, feed, pdf

PDF_URL = PDF_ROOT + "2026-11/example.pdf"


def event(proposal, start: str) -> CalendarEvent:
    instant = datetime.fromisoformat(start)
    return CalendarEvent(
        id=uuid5(NAMESPACE_URL, f"{proposal}/{start}"),
        calendar="MFX",
        instrument=Instrument.MFX,
        proposal_id=proposal,
        start=instant,
        end=instant.replace(hour=23, minute=0),
        last_modified=instant,
    )


class BackfillTests(unittest.TestCase):
    def test_grid_uses_column_positions_and_excludes_ued_and_roster(self):
        with pymupdf.open() as doc:
            page = doc.new_page(width=720, height=250)
            page.insert_text((20, 30), "6/1/2018")
            for day in range(1, 31):
                page.insert_text((80 + day * 20, 30), str(15 if day == 23 else day))
            page.insert_text((20, 50), "DAY")
            page.insert_text((540, 50), "LX35", fontsize=9)
            page.insert_text((20, 70), "MEV-UED")
            page.insert_text((78, 70), "DAY")
            page.insert_text((540, 70), "LX36", fontsize=9)
            doc.new_page().insert_text((20, 30), "LX37")
            response = HTTPResponse(
                status=200,
                headers={"Content-Type": "application/pdf"},
                body=doc.tobytes(),
            )
        with patch("sources.urllib3.request", return_value=response):
            grid = fetch_grid("run16", GridSource(pdf="2026-11/example.pdf", pairs=1))
        self.assertEqual(grid.pairs, {(date(2018, 6, 23), "LX35"): {"DAY"}})

    def test_grid_rejects_missing_headers_and_shifts(self):
        header = [(20, 30, "9/1/2026")]
        days = [(80 + day * 20, 30, str(day)) for day in range(1, 31)]
        for words, message in [
            ([], "No monthly schedule headers"),
            (header + days[:-1], "Incomplete day header"),
            (header + days, "Missing shift rows"),
        ]:
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(ValueError, message),
            ):
                parse_grid(words, PDF_URL)

    def test_backfill_checks_manifests_before_fetching_and_preserves_review(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("sources.urllib3.request") as request,
        ):
            root = Path(tmp)
            (root / "lcls").mkdir()
            active = SETTINGS | {"start": "2026-10-01"}
            (root / "lcls/active.json").write_text(json.dumps(active))
            history = root / "lcls/history.json"
            source = {"pdf": SETTINGS["pdf"], "pairs": 1}
            settings = {
                "start": "2026-09-01",
                "end_exclusive": "2026-10-01",
                "cycles": {"run26": source},
            }
            for change, message in [
                ({"end_exclusive": "2026-10-02"}, "intersects"),
                ({"cycles": {"run27": source}}, "intersects"),
                ({"cycles": {"../run26": source}}, "cycles"),
            ]:
                history.write_text(json.dumps(settings | change))
                with (
                    self.subTest(change=change),
                    self.assertRaisesRegex(ValueError, message),
                ):
                    main(root)
                request.assert_not_called()
                self.assertFalse((root / "review").exists())

            history.write_text(json.dumps(settings))
            request.side_effect = [pdf(), feed(EVENT)]
            main(root)
            path = root / "review/run26.json"
            raw = path.read_bytes()
            self.assertEqual(Schedule.model_validate_json(raw).cycle, path.stem)
            with self.assertRaisesRegex(SystemExit, "previous review"):
                main(root)
            self.assertEqual(path.read_bytes(), raw)

            (root / "review").rename(root / "previous")
            event_id = json.loads(raw)["events"][0]["id"]
            history.write_text(
                json.dumps(settings | {"instrument_flags": {event_id: ["intersects"]}})
            )
            with self.assertRaisesRegex(ValueError, "instrument_flags"):
                main(root)

            flags = ["roster_disagreement", "grid_disagreement"]
            history.write_text(
                json.dumps(settings | {"instrument_flags": {event_id: flags}})
            )
            request.side_effect = [pdf(), feed(EVENT)]
            main(root)
            candidate = json.loads(path.read_bytes())["events"][0]
            self.assertEqual(candidate["quality_flags"], flags)
            self.assertEqual(candidate["cycle_evidence"], "pdf_date")

    def test_multi_day_proposal_and_shared_cycle_are_not_interchangeable(self):
        month = date(2026, 3, 1)
        grids = {
            "run25": Grid(
                {month},
                {
                    (month, "1012510"): {"NIGHT"},
                    (date(2026, 3, 5), "1015854"): {"DAY"},
                },
                PDF_URL,
            ),
            "run26": Grid(
                {month},
                {
                    (date(2026, 3, 4), "1012510"): {"DAY"},
                    (date(2026, 3, 8), "1015920"): {"DAY"},
                },
                PDF_URL,
            ),
        }
        early = event("1012510", "2026-03-02T08:30:00+00:00")
        late = event("1012510", "2026-03-07T02:00:00+00:00")
        overlap = event("1012510", "2026-03-04T14:00:00+00:00")
        extra = event("1015920", "2026-03-09T16:00:00+00:00")
        duplicate = event("1015854", "2026-03-05T14:00:00+00:00")
        events = [
            early,
            overlap,
            late,
            extra,
            duplicate.model_copy(update={"id": uuid5(NAMESPACE_URL, "duplicate")}),
            duplicate,
            event("1019999", late.start.isoformat()),
        ]
        schedules, report = compare(grids, events)
        for cycle, expected in [("run25", early), ("run26", late)]:
            self.assertEqual(
                [row.model_dump() for row in schedules[cycle].events],
                [
                    expected.model_dump()
                    | {"cycle_evidence": "pdf_proposal", "quality_flags": []}
                ],
            )
        self.assertEqual(
            Counter(item["reason"] for item in report["unassigned"]),
            {
                "ambiguous_cycle": 1,
                "outside_grid": 1,
                "duplicate_event": 2,
                "no_pdf_proposal": 1,
            },
        )
        self.assertEqual(
            [item["reason"] for item in report["pdf_discrepancies"]],
            ["after_midnight", "adjacent_day"],
        )

    def test_empty_cycle_keeps_diagnostics_without_writing_candidates(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "sources.urllib3.request",
                side_effect=[pdf(), feed(EVENT.replace("1012510", "1012511"))],
            ),
        ):
            root = Path(tmp)
            (root / "lcls").mkdir()
            (root / "lcls/active.json").write_text(
                json.dumps(SETTINGS | {"start": "2026-10-01"})
            )
            history = {
                "start": "2026-09-01",
                "end_exclusive": "2026-10-01",
                "cycles": {"run26": {"pdf": SETTINGS["pdf"], "pairs": 1}},
            }
            (root / "lcls/history.json").write_text(json.dumps(history))
            with self.assertRaisesRegex(SystemExit, "run26"):
                main(root)
            report = json.loads((root / "review/report.json").read_bytes())
            self.assertEqual(report["cycles"]["run26"]["candidates"], 0)
            self.assertEqual(report["unassigned"][0]["reason"], "no_pdf_proposal")
            self.assertEqual(
                report["pdf_discrepancies"][0]["reason"], "no_feed_proposal"
            )
            self.assertFalse((root / "review/run26.json").exists())

    def test_null_proposal_requires_one_printed_pacific_window(self):
        january, march = date(2026, 1, 1), date(2026, 3, 1)
        grids = {
            "run25": Grid(
                {january, march},
                {(january, "1012510"): {"DAY"}, (march, "1012510"): {"NIGHT"}},
                PDF_URL,
            ),
            "run26": Grid(
                {march},
                {(march, "1015854"): {"DAY"}, (date(2026, 3, 3), "1015854"): {"DAY"}},
                PDF_URL,
            ),
        }
        missing_month = event(None, "2026-02-15T12:00:00+00:00")
        overlap = event(None, "2026-03-02T07:59:00+00:00")
        unique = event(None, "2026-03-02T08:00:00+00:00")
        january_event = event("1012510", "2026-01-01T12:00:00+00:00")
        schedules, report = compare(
            grids, [january_event, missing_month, overlap, unique]
        )
        self.assertEqual(
            [row.id for row in schedules["run25"].events], [january_event.id]
        )
        self.assertEqual(
            [row.model_dump() for row in schedules["run26"].events],
            [
                unique.model_dump()
                | {"cycle_evidence": "date_only", "quality_flags": []}
            ],
        )
        self.assertIsNone(unique.proposal_id)
        self.assertEqual(report["cycles"]["run26"]["date_only"], 1)
        self.assertEqual(report["cycles"]["run26"]["same_day"], 0)
        self.assertEqual(
            report["unassigned"],
            [
                {
                    "reason": "outside_grid",
                    "event": missing_month.model_dump(mode="json"),
                },
                {"reason": "ambiguous_cycle", "event": overlap.model_dump(mode="json")},
            ],
        )

    def test_historical_instruments_keep_the_current_source_label(self):
        for calendar, expected in [("TMO-NC", "amo"), ("TXI-NC", "sxr")]:
            with (
                self.subTest(calendar=calendar),
                patch(
                    "sources.urllib3.request",
                    return_value=feed(EVENT.replace("20260901", "20180901")),
                ),
            ):
                rows = calendar_events(
                    calendar,
                    "example",
                    datetime(2018, 1, 1, tzinfo=UTC),
                    datetime(2019, 1, 1, tzinfo=UTC),
                )
                self.assertEqual(rows[0].instrument, expected)
                self.assertEqual(rows[0].calendar, calendar)
