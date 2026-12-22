from datetime import date

import pymupdf

from models import (
    PDF_ROOT,
    Beam,
    Grid,
    GridSlot,
    Instrument,
    Roster,
    RosterEntry,
    Run,
    ScheduleSource,
    Shift,
)

PDF = "2026-11/example.pdf"
PDF_URL = PDF_ROOT + PDF
COLUMNS = ["Prop No", "Spokesperson", "Title", "Inst"]


def slot(
    proposal: str | None,
    first: date,
    last: date | None = None,
    shift: Shift = Shift.DAY,
    beam: Beam = Beam.LCLS_NC,
    instrument: Instrument | None = Instrument.MFX,
) -> GridSlot:
    return GridSlot(
        beam=beam,
        shift=shift,
        instrument=instrument,
        endstation=None,
        proposal_id=proposal,
        activity=None if proposal else "COMM",
        first_day=first,
        last_day=last or first,
    )


def roster(*proposals: str) -> Roster:
    return Roster(
        columns=COLUMNS,
        entries=[
            RosterEntry(
                proposal_id=proposal,
                activity=None,
                instrument=Instrument.MFX,
                endstation=None,
                spokesperson=None,
                title="Example",
            )
            for proposal in proposals
        ],
    )


def run(cycle: str, months: list[date], *slots: GridSlot) -> Run:
    return Run(
        schema_version=1,
        facility="lcls",
        cycle=cycle,
        source=ScheduleSource(schedule=PDF_URL),
        grid=Grid(months=months, slots=list(slots)),
        roster=roster("1012510", "1012511"),
        timezone="America/Los_Angeles",
        events=[],
    )


def add_table(
    document: pymupdf.Document, rows: list[list[str]], ruled: bool = True
) -> None:
    """Adds a page with a proposal table, as the PDFs print after the grid."""
    page = document.new_page(width=800, height=400)
    edges = [20, 120, 260, 360, 580, 680, 780][: len(rows[0]) + 1]
    for i, row in enumerate(rows):
        top = 40 + i * 30
        for left, text in zip(edges, row):
            page.insert_text((left + 4, top + 20), text, fontsize=9)
        page.draw_line((edges[0], top), (edges[-1], top))
    bottom = 40 + len(rows) * 30
    page.draw_line((edges[0], bottom), (edges[-1], bottom))
    if ruled:
        for x in edges:
            page.draw_line((x, 40), (x, bottom))
