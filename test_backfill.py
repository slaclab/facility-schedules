import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from backfill import compare, main
from models import (
    PDF_ROOT,
    Beam,
    CalendarEvent,
    Grid,
    GridSlot,
    Instrument,
    Schedule,
    ScheduleSource,
    Shift,
)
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


def slot(
    proposal: str,
    day: date,
    shift: Shift,
    beam: Beam = Beam.LCLS_NC,
    instrument: Instrument = Instrument.MFX,
) -> GridSlot:
    return GridSlot(
        beam=beam,
        shift=shift,
        instrument=instrument,
        endstation=None,
        proposal_id=proposal,
        activity=None,
        first_day=day,
        last_day=day,
    )


def grid(cycle: str, months: list[date], *slots: GridSlot) -> Grid:
    return Grid(
        schema_version=1,
        facility="lcls",
        cycle=cycle,
        source=ScheduleSource(schedule=PDF_URL),
        months=months,
        slots=list(slots),
    )


class BackfillTests(unittest.TestCase):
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
            source = {"pdf": SETTINGS["pdf"]}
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
            # The feeds and the grid compute these.
            for computed in ["intersects", "grid_disagreement"]:
                flags = {"instrument_flags": {event_id: [computed]}}
                history.write_text(json.dumps(settings | flags))
                with self.assertRaisesRegex(ValueError, "instrument_flags"):
                    main(root)

            flags = ["roster_disagreement", "no_instrument_confirmation"]
            history.write_text(
                json.dumps(settings | {"instrument_flags": {event_id: flags}})
            )
            request.side_effect = [pdf(), feed(EVENT)]
            main(root)
            candidate = json.loads(path.read_bytes())["events"][0]
            self.assertEqual(candidate["quality_flags"], flags)
            self.assertEqual(candidate["cycle_evidence"], "pdf_date")

    def test_multi_day_proposal_and_shared_cycle_are_not_interchangeable(self):
        months = [date(2026, 3, 1)]
        grids = {
            "run25": grid(
                "run25",
                months,
                slot("1012510", date(2026, 3, 1), Shift.NIGHT),
                slot("1015854", date(2026, 3, 5), Shift.DAY),
                slot("1015000", date(2026, 3, 3), Shift.DAY),
            ),
            "run26": grid(
                "run26",
                months,
                slot("1012510", date(2026, 3, 4), Shift.DAY),
                slot("1015920", date(2026, 3, 8), Shift.DAY),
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
        # Early starts after midnight, inside its night shift.
        for cycle, expected, evidence in [
            ("run25", early, "pdf_date"),
            ("run26", late, "pdf_proposal"),
        ]:
            self.assertEqual(
                [row.model_dump() for row in schedules[cycle].events],
                [
                    expected.model_dump()
                    | {"cycle_evidence": evidence, "quality_flags": []}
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
            ["no_feed_proposal", "no_event_in_slot"],
        )

    def test_events_after_midnight_belong_to_their_night_shift(self):
        nights = [
            slot("1015923", date(2026, 7, 19), Shift.NIGHT),
            slot("1015923", date(2026, 7, 31), Shift.NIGHT),
        ]
        grids = {"run26": grid("run26", [date(2026, 7, 1)], *nights)}
        events = [
            # 00:30 Pacific, inside the July 19 night.
            event("1015923", "2026-07-20T07:30:00+00:00"),
            # Inside the July 31 night; August unprinted.
            event("1015923", "2026-08-01T08:00:00+00:00"),
        ]
        schedules, report = compare(grids, events)
        self.assertEqual(report["unassigned"], [])
        self.assertEqual(
            [row.id for row in schedules["run26"].events], [e.id for e in events]
        )

    def test_ued_bars_neither_widen_cycles_nor_need_a_feed(self):
        months = [date(2026, 3, 1)]
        # No calendar covers MeV-UED, and its bars start early.
        ued = slot("U110", date(2026, 3, 1), Shift.DAY, Beam.MEV_UED, Instrument.UED)
        grids = {
            "run25": grid(
                "run25", months, slot("1012510", date(2026, 3, 2), Shift.DAY)
            ),
            "run26": grid(
                "run26", months, ued, slot("1015854", date(2026, 3, 10), Shift.DAY)
            ),
        }
        unlabelled = event(None, "2026-03-02T17:00:00+00:00")
        events = [
            event("1012510", "2026-03-02T16:00:00+00:00"),
            unlabelled,
            event("1015854", "2026-03-10T16:00:00+00:00"),
        ]
        schedules, report = compare(grids, events)
        self.assertEqual(
            [row.id for row in schedules["run25"].events],
            [events[0].id, unlabelled.id],
        )
        self.assertEqual(report["unassigned"], [])
        self.assertEqual(report["pdf_discrepancies"], [])
        self.assertEqual(report["cycles"]["run26"]["pdf_slots"], 1)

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
                "cycles": {"run26": {"pdf": SETTINGS["pdf"]}},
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
            "run25": grid(
                "run25",
                [january, march],
                slot("1012510", january, Shift.DAY),
                slot("1012510", march, Shift.NIGHT),
            ),
            "run26": grid(
                "run26",
                [march],
                slot("1015854", march, Shift.DAY),
                slot("1015854", date(2026, 3, 3), Shift.DAY),
            ),
        }
        missing_month = event(None, "2026-02-15T12:00:00+00:00")
        overlap = event(None, "2026-03-02T07:59:00+00:00")
        unique = event(None, "2026-03-02T15:30:00+00:00")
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
        self.assertEqual(report["cycles"]["run26"]["slots_with_events"], 0)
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
