from collections import Counter, defaultdict
from datetime import date, timedelta
from enum import StrEnum
from pathlib import Path

from calendars import fetch_events
from evidence import (
    Cell,
    event_cells,
    event_days,
    label_events,
    slot_cells,
    xray_slots,
)
from models import (
    ROOT,
    CalendarEvent,
    Cycle,
    CycleEvidence,
    Grid,
    GridSlot,
    InstrumentFlags,
    Model,
    Proposal,
    ScheduleEvent,
    Shift,
    Window,
    midnight,
)
from page import fetch_listing
from runs import fetch_run, with_events
from store import Archive, File, RunFiles


class SlotGap(StrEnum):
    NO_FEED_PROPOSAL = "no_feed_proposal"
    NO_EVENT_IN_SLOT = "no_event_in_slot"


class Rejection(StrEnum):
    DUPLICATE_EVENT = "duplicate_event"
    NO_PDF_PROPOSAL = "no_pdf_proposal"
    OUTSIDE_GRID = "outside_grid"
    AMBIGUOUS_CYCLE = "ambiguous_cycle"


class Discrepancy(Model):
    cycle: Cycle
    first_day: date
    last_day: date
    shift: Shift
    proposal_id: Proposal | None
    reason: SlotGap


class UnassignedEvent(Model):
    reason: Rejection
    event: CalendarEvent


class CycleSummary(Model):
    first_day: date
    last_day: date
    pdf_slots: int
    slots_with_events: int
    candidates: int
    date_only: int


class Report(Model):
    feed_events: int
    cycles: dict[Cycle, CycleSummary]
    pdf_discrepancies: list[Discrepancy]
    unassigned: list[UnassignedEvent]


def slot_gap(
    slot: GridSlot, covered: dict[Proposal | None, set[Cell]]
) -> SlotGap | None:
    if slot.proposal_id not in covered:
        return SlotGap.NO_FEED_PROPOSAL
    if slot_cells(slot) & covered[slot.proposal_id]:
        return None
    return SlotGap.NO_EVENT_IN_SLOT


def event_key(event: CalendarEvent) -> tuple:
    return event.calendar, event.start, event.end, event.proposal_id


def beamtime(grid: Grid) -> Window:
    printed = xray_slots(grid)
    return Window(
        start=min(slot.first_day for slot in printed),
        end_exclusive=max(slot.last_day for slot in printed) + timedelta(days=1),
    )


def partition(
    grids: dict[Cycle, Grid], events: list[CalendarEvent]
) -> tuple[dict[Cycle, list[CalendarEvent]], list[UnassignedEvent]]:
    windows = {cycle: beamtime(grid) for cycle, grid in grids.items()}
    proposals: dict[Proposal | None, list[Cycle]] = defaultdict(list)
    for cycle, grid in grids.items():
        for proposal in {slot.proposal_id for slot in xray_slots(grid)}:
            proposals[proposal].append(cycle)
    # An event without a proposal can belong to any run.
    proposals[None] = list(grids)

    copies = Counter(map(event_key, events))
    assigned: dict[Cycle, list[CalendarEvent]] = defaultdict(list)
    unassigned = []
    for event in events:
        candidates = proposals.get(event.proposal_id, [])
        # A single label can span several shifts.
        eligible = [
            cycle
            for cycle in candidates
            if any(
                day in windows[cycle] and grids[cycle].prints(day)
                for day in event_days(event)
            )
        ]
        if copies[event_key(event)] > 1:
            reason = Rejection.DUPLICATE_EVENT
        elif not candidates:
            reason = Rejection.NO_PDF_PROPOSAL
        elif not eligible:
            reason = Rejection.OUTSIDE_GRID
        elif len(eligible) > 1:
            reason = Rejection.AMBIGUOUS_CYCLE
        else:
            assigned[eligible[0]].append(event)
            continue
        unassigned.append(UnassignedEvent(reason=reason, event=event))
    return assigned, unassigned


def compare(
    grids: dict[Cycle, Grid],
    events: list[CalendarEvent],
    flags: InstrumentFlags | None = None,
) -> tuple[dict[Cycle, list[ScheduleEvent]], Report]:
    assigned, unassigned = partition(grids, events)
    labelled = {
        cycle: label_events(grid, assigned[cycle], flags)
        for cycle, grid in grids.items()
    }
    covered: dict[Proposal | None, set[Cell]] = defaultdict(set)
    for event in events:
        covered[event.proposal_id].update(event_cells(event))
    cycles = {}
    discrepancies = []
    for cycle, grid in grids.items():
        printed = xray_slots(grid)
        gaps = [
            Discrepancy(
                cycle=cycle,
                first_day=slot.first_day,
                last_day=slot.last_day,
                shift=slot.shift,
                proposal_id=slot.proposal_id,
                reason=reason,
            )
            for slot in printed
            if (reason := slot_gap(slot, covered))
        ]
        discrepancies += gaps
        candidates = labelled[cycle]
        cycles[cycle] = CycleSummary(
            first_day=min(slot.first_day for slot in printed),
            last_day=max(slot.last_day for slot in printed),
            pdf_slots=len(printed),
            slots_with_events=len(printed) - len(gaps),
            candidates=len(candidates),
            date_only=sum(
                event.cycle_evidence == CycleEvidence.DATE_ONLY for event in candidates
            ),
        )
    report = Report(
        feed_events=len(events),
        cycles=cycles,
        pdf_discrepancies=discrepancies,
        unassigned=unassigned,
    )
    return labelled, report


def main(root: Path = ROOT) -> None:
    output = root / "review"
    if output.exists():
        raise SystemExit("Move the previous review directory before regenerating")
    archive = Archive(root / "lcls")
    history = archive.history.read()
    newest = archive.runs.all()[-1]
    if (
        history.end_exclusive > newest.grid.window.start
        or newest.cycle in history.cycles
    ):
        raise ValueError(f"History intersects {newest.cycle}")
    calendars = fetch_listing().calendars
    runs = {
        cycle: fetch_run(cycle, source.url) for cycle, source in history.cycles.items()
    }
    events = fetch_events(
        calendars, midnight(history.start), midnight(history.end_exclusive)
    )
    grids = {cycle: run.grid for cycle, run in runs.items()}
    labelled, report = compare(grids, events, history.instrument_flags)
    File(output / "report.json", Report).save(report)
    empty = sorted(cycle for cycle in runs if not labelled[cycle])
    if empty:
        raise SystemExit(
            f"No candidates for {', '.join(empty)}; see review/report.json"
        )
    for cycle, run in runs.items():
        RunFiles(output).save(with_events(run, labelled[cycle]))
    print(f"{len(events)} events, {len(report.unassigned)} unassigned")
    print(f"{len(report.pdf_discrepancies)} PDF discrepancies; see review/report.json")


if __name__ == "__main__":
    main()
