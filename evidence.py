from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import NamedTuple
from uuid import UUID

from models import (
    PACIFIC,
    Beam,
    CalendarEvent,
    CalendarName,
    CycleEvidence,
    CyclePeriod,
    Grid,
    GridSlot,
    InstrumentFlags,
    QualityFlag,
    Run,
    ScheduleEvent,
    Shift,
)

# Shifts start at 06:00 or 09:00; these split both.
DAY_START = time(7, 30)
NIGHT_START = time(19, 30)


def intersecting_ids(events: Sequence[CalendarEvent]) -> set[UUID]:
    running: dict[CalendarName, list[CalendarEvent]] = defaultdict(list)
    intersecting: set[UUID] = set()
    for event in sorted(events, key=lambda e: e.start):
        current = [e for e in running[event.calendar] if event.start < e.end]
        # Only rival proposals leave the slot ambiguous.
        for other in current:
            if None not in (event.proposal_id, other.proposal_id) and (
                event.proposal_id != other.proposal_id
            ):
                intersecting.update((other.id, event.id))
        running[event.calendar] = [*current, event]
    return intersecting


class Cell(NamedTuple):
    day: date
    shift: Shift


def cell_bounds(cell: Cell, day_start: time = DAY_START) -> tuple[datetime, datetime]:
    start = datetime.combine(cell.day, day_start, PACIFIC)
    if cell.shift == Shift.NIGHT:
        start += timedelta(hours=12)
    # Same-zone arithmetic keeps wall-clock times across DST.
    return start, start + timedelta(hours=12)


def event_cells(event: CalendarEvent) -> list[Cell]:
    first = event.local_start.date() - timedelta(days=1)
    days = (event.end.astimezone(PACIFIC).date() - first).days + 1
    cells = []
    for offset in range(days):
        for shift in Shift:
            cell = Cell(first + timedelta(days=offset), shift)
            start, end = cell_bounds(cell)
            # A quarter keeps the 1.5 h a shift spills past its split.
            if 4 * (min(end, event.end) - max(start, event.start)) >= end - start:
                cells.append(cell)
    if cells:
        return cells
    # Short events take the shift holding their midpoint.
    middle = (event.start + (event.end - event.start) / 2).astimezone(PACIFIC)
    if middle.time() < DAY_START:
        return [Cell(middle.date() - timedelta(days=1), Shift.NIGHT)]
    if middle.time() < NIGHT_START:
        return [Cell(middle.date(), Shift.DAY)]
    return [Cell(middle.date(), Shift.NIGHT)]


def event_days(event: CalendarEvent) -> set[date]:
    # A night shift past midnight keeps its first day.
    return {event.local_start.date(), *(cell.day for cell in event_cells(event))}


def slot_cells(slot: GridSlot) -> set[Cell]:
    days = (slot.last_day - slot.first_day).days + 1
    return {
        Cell(slot.first_day + timedelta(days=offset), slot.shift)
        for offset in range(days)
    }


def grid_cells(grid: Grid) -> dict[Cell, list[GridSlot]]:
    cells: dict[Cell, list[GridSlot]] = defaultdict(list)
    for slot in grid.slots:
        for cell in slot_cells(slot):
            cells[cell].append(slot)
    return cells


def xray_slots(grid: Grid) -> list[GridSlot]:
    # No calendar covers MeV-UED; its bars start early.
    return [s for s in grid.slots if s.proposal_id and s.beam != Beam.MEV_UED]


def first_slot(grid: Grid) -> Cell | None:
    # Commissioning counts. Cells sort by day, then "day" before "night".
    xray = [slot for slot in grid.slots if slot.beam != Beam.MEV_UED]
    return min((Cell(slot.first_day, slot.shift) for slot in xray), default=None)


def label_events(
    grid: Grid, events: Sequence[CalendarEvent], flags: InstrumentFlags | None = None
) -> list[ScheduleEvent]:
    """Compares each event with the grid; `flags` adds the ones set by hand."""
    proposals = {slot.proposal_id for slot in grid.slots} - {None}
    cells = grid_cells(grid)
    intersecting = intersecting_ids(events)
    rows = []
    for event in events:
        proposal = event.proposal_id
        matches = [
            slot
            for cell in event_cells(event)
            for slot in cells.get(cell, [])
            if proposal and slot.proposal_id == proposal
        ]
        if matches:
            evidence = CycleEvidence.PDF_DATE
        elif proposal in proposals:
            evidence = CycleEvidence.PDF_PROPOSAL
        else:
            evidence = CycleEvidence.DATE_ONLY
        quality: list[QualityFlag] = []
        # Off its shifts, the proposal's bars anywhere decide.
        drawn = matches or [
            s for s in grid.slots if proposal and s.proposal_id == proposal
        ]
        colors = {slot.instrument for slot in drawn} - {None}
        if colors and event.instrument not in colors:
            quality.append(QualityFlag.GRID_DISAGREEMENT)
        if event.id in intersecting:
            quality.append(QualityFlag.INTERSECTS)
        if event.end - event.start >= timedelta(days=1):
            quality.append(QualityFlag.MULTI_DAY)
        if flags:
            quality += flags.get(event.id, [])
        rows.append(
            ScheduleEvent(
                **event.model_dump(include=set(CalendarEvent.model_fields)),
                cycle_evidence=evidence,
                quality_flags=quality,
            )
        )
    return rows


def shift_clock(events: list[ScheduleEvent], near: datetime) -> time | None:
    # Shifts began at 09:00 until 2022, then 06:00.
    starts = [
        event.local_start
        for event in events
        if abs(event.start - near) < timedelta(days=30)
        # Wall-clock length, so nights across DST count.
        and event.end.astimezone(PACIFIC) - event.local_start == timedelta(hours=12)
    ]
    clocks = Counter(time(start.hour % 12, start.minute) for start in starts)
    return clocks.most_common(1)[0][0] if clocks else None


def cycle_period(run: Run) -> CyclePeriod:
    proposals = {row.proposal_id for row in run.roster.entries if row.proposal_id}
    agreed = [
        event
        for event in run.events
        if event.proposal_id in proposals
        and event.cycle_evidence == CycleEvidence.PDF_DATE
    ]
    if not agreed:
        return CyclePeriod(name=run.cycle)
    cells = grid_cells(run.grid)
    # Events can spill into another proposal's shift.
    drawn = [
        cell
        for event in agreed
        for cell in event_cells(event)
        if any(slot.proposal_id == event.proposal_id for slot in cells.get(cell, []))
    ]
    first = min(drawn, key=lambda cell: cell_bounds(cell)[0])
    last = max(drawn, key=lambda cell: cell_bounds(cell)[0])
    opening = shift_clock(agreed, min(event.start for event in agreed))
    closing = shift_clock(agreed, max(event.end for event in agreed))
    if opening is None or closing is None:
        return CyclePeriod(name=run.cycle)
    return CyclePeriod(
        name=run.cycle,
        start_time=cell_bounds(first, opening)[0],
        end_time=cell_bounds(last, closing)[1],
    )
