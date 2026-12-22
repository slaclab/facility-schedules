import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from fixtures import PDF_URL, run, slot
from models import LCLS, HistoryConfig, PdfSource
from runs import main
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
            for cycle in ("run26", "run27"):
                archive.runs.save(run(cycle, [september], slot("1019999", september)))
            main(archive)
            run26, run27 = archive.runs.all()
        urls = [call.args[1] for call in request.call_args_list]
        self.assertEqual(urls, [pin.url, PDF_URL])
        self.assertEqual(run26.source.schedule, pin.url)
        self.assertEqual(run27.grid.slots[0].proposal_id, "1012510")
