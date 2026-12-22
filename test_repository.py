import json
import unittest
from itertools import pairwise

from pydantic import ValidationError

from evidence import label_events
from models import (
    ROOT,
    SCHEMAS,
    ScheduleCycles,
    schema,
)
from runs import xray_cycles
from store import Archive


class RepositoryTests(unittest.TestCase):
    def test_schema_matches_published_model(self):
        for filename, model in SCHEMAS.items():
            with self.subTest(filename=filename):
                published = json.loads((ROOT / "schemas" / filename).read_text())
                self.assertEqual(published, schema(model))

    def test_cycles_can_have_partial_dates(self):
        ScheduleCycles.model_validate_json(
            json.dumps(
                {
                    "name": "Example",
                    "cycles": [
                        {"name": "run1", "start_time": "2026-01-01T00:00:00Z"},
                        {"name": "run2", "end_time": "2026-02-01T00:00:00Z"},
                    ],
                }
            )
        )

    def test_invalid_cycles(self):
        start = "2026-01-01T00:00:00Z"
        for cycles in [
            [{"name": "run1"}, {"name": "run1", "start_time": start}],
            [{"name": "run1", "start_time": start, "end_time": start}],
            [{"name": "run1", "start_time": start, "end_time": "2025-12-31T23:00:00Z"}],
            [{"name": "run1", "start_time": "2026-01-01"}],
        ]:
            with self.subTest(cycles=cycles), self.assertRaises(ValidationError):
                ScheduleCycles.model_validate_json(
                    json.dumps({"name": "Example", "cycles": cycles})
                )

    def test_every_run_is_a_listed_cycle(self):
        archive = Archive()
        archive.ued_cycles.read()
        names = {cycle.name for cycle in archive.xray_cycles.read().cycles}
        self.assertLessEqual(set(archive.history.read().cycles), names)
        self.assertLessEqual(set(archive.runs.cycles()), names)

    def test_history_ends_before_the_newest_run(self):
        history, newest = Archive().history.read(), Archive().runs.all()[-1]
        self.assertLessEqual(history.end_exclusive, newest.grid.window.start)
        self.assertNotIn(newest.cycle, history.cycles)

    def test_committed_evidence_follows_committed_grids(self):
        flags = Archive().history.read().instrument_flags
        runs = Archive().runs.all()
        self.assertTrue(runs)
        for run in runs:
            with self.subTest(cycle=run.cycle):
                self.assertEqual(run.events, label_events(run.grid, run.events, flags))

    def test_committed_cycle_dates_follow_schedules_and_rosters(self):
        committed = Archive().xray_cycles.read()
        self.assertEqual(committed, xray_cycles(Archive()))
        dated = [cycle for cycle in committed.cycles if cycle.start_time]
        self.assertGreaterEqual(len(dated), 16)
        for earlier, later in pairwise(dated):
            with self.subTest(cycle=later.name):
                self.assertLessEqual(earlier.end_time, later.start_time)
