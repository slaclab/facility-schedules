from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta
from typing import NamedTuple
from uuid import UUID

from models import (
    HAND_READ,
    PACIFIC,
    Beam,
    CalendarEvent,
    CalendarName,
    CycleEvidence,
    Grid,
    GridSlot,
    QualityFlag,
    Roster,
    Schedule,
    ScheduleEvent,
    Shift,
)

# Shifts start at 06:00 or 09:00; these split both.
DAY_START = time(7, 30)
NIGHT_START = time(19, 30)
HAND_READ_STARTS = {Shift.DAY: time(9), Shift.NIGHT: time(21)}
# Run 1 had three 8-hour shifts; its night covers the last two.
RUN_1_STARTS = {Shift.DAY: time(8), Shift.NIGHT: time(16)}


def intersecting_ids(events: list[CalendarEvent]) -> set[UUID]:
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


def build_schedule(grid: Grid, events: list[CalendarEvent]) -> Schedule:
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
        flags: list[QualityFlag] = []
        # Off its shifts, the proposal's bars anywhere decide.
        drawn = matches or [
            s for s in grid.slots if proposal and s.proposal_id == proposal
        ]
        colors = {slot.instrument for slot in drawn} - {None}
        if colors and event.instrument not in colors:
            flags.append(QualityFlag.GRID_DISAGREEMENT)
        if event.id in intersecting:
            flags.append(QualityFlag.INTERSECTS)
        if event.end - event.start >= timedelta(days=1):
            flags.append(QualityFlag.MULTI_DAY)
        rows.append(
            ScheduleEvent(
                **event.model_dump(), cycle_evidence=evidence, quality_flags=flags
            )
        )
    return Schedule(
        schema_version=1,
        facility="lcls",
        cycle=grid.cycle,
        start_time=None,
        end_time=None,
        source=grid.source,
        events=rows,
    )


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


def hand_read_dates(grid: Grid) -> tuple[datetime, datetime]:
    starts = RUN_1_STARTS if grid.cycle == "run1" else HAND_READ_STARTS
    shifts = [cell for slot in xray_slots(grid) for cell in slot_cells(slot)]
    first, last = min(shifts), max(shifts)

    # A shift ends when the next one starts.
    if last.shift == Shift.DAY:
        end = datetime.combine(last.day, starts[Shift.NIGHT], PACIFIC)
    else:
        next_day = last.day + timedelta(days=1)
        end = datetime.combine(next_day, starts[Shift.DAY], PACIFIC)

    return datetime.combine(first.day, starts[first.shift], PACIFIC), end


def set_dates(schedule: Schedule, grid: Grid, roster: Roster | None) -> None:
    """Dates a run from the first to the last shift its grid and calendars share.

    Only the roster's proposals count. A hand-read run has only its grid.
    """
    schedule.start_time = schedule.end_time = None
    if schedule.cycle in HAND_READ:
        start, end = hand_read_dates(grid)
        schedule.start_time = start.astimezone(UTC)
        schedule.end_time = end.astimezone(UTC)
        return
    if roster is None:
        return
    proposals = {row.proposal_id for row in roster.entries if row.proposal_id}
    agreed = [
        event
        for event in schedule.events
        if event.proposal_id in proposals
        and event.cycle_evidence == CycleEvidence.PDF_DATE
    ]
    if not agreed:
        return
    cells = grid_cells(grid)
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
        return
    schedule.start_time = cell_bounds(first, opening)[0].astimezone(UTC)
    schedule.end_time = cell_bounds(last, closing)[1].astimezone(UTC)
