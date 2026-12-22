import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from fixtures import PDF_URL, run, slot
from models import (
    LCLS,
    CyclePeriod,
    HistoryConfig,
    PdfSource,
    ScheduleCycles,
    midnight,
)
from runs import main, xray_cycles
from store import Archive
from test_sync import pdf


class RereadTests(unittest.TestCase):
    def test_history_repins_a_run_and_others_keep_their_pdf(self):
        pin = PdfSource(pdf="2026-04/LCLS_Run26_Schedule-v99.pdf")
        september = date(2026, 9, 1)
        history = HistoryConfig(
            start=date(2026, 1, 1), end_exclusive=september, cycles={"run26": pin}
        )
        with (
            tempfile.TemporaryDirectory() as name,
            patch("urllib3.request", side_effect=lambda *_, **__: pdf()) as request,
        ):
            archive = Archive(Path(name))
            archive.history.save(history)
            shutil.copy(LCLS / "people.json", name)
            archive.xray_cycles.save(
                ScheduleCycles(name="X-ray", cycles=[CyclePeriod(name="run26")])
            )
            for cycle in ("run26", "run27"):
                archive.runs.save(run(cycle, [september], slot("1019999", september)))
            main(archive)
            run26, run27 = archive.runs.all()
            listed = archive.xray_cycles.read().cycles
        urls = [call.args[1] for call in request.call_args_list]
        self.assertEqual(urls, [pin.url, PDF_URL])
        self.assertEqual(run26.source.schedule, pin.url)
        self.assertEqual(run27.grid.slots[0].proposal_id, "1012510")
        self.assertEqual([cycle.name for cycle in listed], ["run26", "run27"])

    def test_a_run_with_emptied_events_keeps_its_dates(self):
        september = date(2026, 9, 1)
        dated = CyclePeriod(name="run27", start_time=midnight(september))
        with tempfile.TemporaryDirectory() as name:
            archive = Archive(Path(name))
            archive.xray_cycles.save(ScheduleCycles(name="X-ray", cycles=[dated]))
            for cycle in ("run27", "run28"):
                archive.runs.save(run(cycle, [september], slot("1012510", september)))
            periods = xray_cycles(archive).cycles
        self.assertEqual(periods, [dated, CyclePeriod(name="run28")])
