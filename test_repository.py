import json
import unittest
from itertools import pairwise

from pydantic import ValidationError

from evidence import build_schedule, set_dates
from models import (
    ROOT,
    SCHEMAS,
    ActiveConfig,
    CalendarEvent,
    Schedule,
    schema,
)
from store import Archive
from test_sync import SETTINGS


class RepositoryTests(unittest.TestCase):
    def test_schema_matches_published_model(self):
        for filename, model in SCHEMAS.items():
            with self.subTest(filename=filename):
                published = json.loads((ROOT / "schemas" / filename).read_text())
                self.assertEqual(published, schema(model))

    def test_a_run_ends_after_it_starts(self):
        run = json.loads(Archive().schedules.read("run26").model_dump_json())
        for end in (run["start_time"], "2025-12-31T23:00:00Z"):
            with (
                self.subTest(end=end),
                self.assertRaisesRegex(ValidationError, "end_time must follow"),
            ):
                Schedule.model_validate_json(json.dumps(run | {"end_time": end}))

    def test_repository_config(self):
        archive = Archive()
        active, history = archive.active.read(), archive.history.read()
        self.assertLessEqual(history.end_exclusive, active.start)
        self.assertNotIn(active.cycle, history.cycles)
        self.assertLessEqual(set(history.cycles), set(archive.schedules.cycles()))

    def test_invalid_refresh_settings(self):
        for change in [
            {"cycle": "../run27"},
            {"pdf": "../example.pdf"},
            {"start": SETTINGS["end_exclusive"]},
            {"calendars": {"unknown": "a"}},
            {"calendars": {"MFX": "a", "CXI": "a"}},
            {"unexpected": 1},
        ]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                ActiveConfig.model_validate_json(json.dumps(SETTINGS | change))

    def test_committed_evidence_follows_committed_grids(self):
        archive = Archive()
        flags = archive.history.read().instrument_flags
        schedules = archive.schedules.all()
        self.assertTrue(schedules)
        for schedule in schedules:
            with self.subTest(cycle=schedule.cycle):
                grid = archive.grids.read(schedule.cycle)
                self.assertEqual(grid.source, schedule.source)
                events = [
                    CalendarEvent.model_validate(
                        event.model_dump(exclude={"cycle_evidence", "quality_flags"})
                    )
                    for event in schedule.events
                ]
                rebuilt = build_schedule(grid, events)
                self.assertEqual(
                    [(e.cycle_evidence, e.quality_flags) for e in schedule.events],
                    [
                        (e.cycle_evidence, e.quality_flags + flags.get(e.id, []))
                        for e in rebuilt.events
                    ],
                )

    def test_committed_cycle_dates_follow_schedules_and_rosters(self):
        archive = Archive()
        schedules = archive.schedules.all()
        for schedule in schedules:
            with self.subTest(cycle=schedule.cycle):
                rebuilt = schedule.model_copy()
                grid = archive.grids.read(schedule.cycle)
                set_dates(rebuilt, grid, archive.rosters.read(schedule.cycle))
                self.assertEqual(rebuilt.model_dump_json(), schedule.model_dump_json())
        # A new run has no dates until its grid and calendars agree.
        dated = [schedule for schedule in schedules if schedule.start_time]
        self.assertLessEqual(
            set(archive.history.read().cycles), {schedule.cycle for schedule in dated}
        )
        for earlier, later in pairwise(dated):
            with self.subTest(cycle=later.cycle):
                self.assertLessEqual(earlier.end_time, later.start_time)
