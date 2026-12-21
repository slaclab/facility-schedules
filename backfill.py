import json
from collections import Counter, defaultdict
from datetime import datetime, time
from pathlib import Path

from models import (
    PACIFIC,
    ROOT,
    ActiveConfig,
    Beam,
    CalendarEvent,
    CycleEvidence,
    Grid,
    GridSlot,
    HistoryConfig,
    Schedule,
)
from sources import fetch_grid
from sync import Cell, build_schedule, event_cells, fetch_events, slot_cells


def xray_slots(grid: Grid) -> list[GridSlot]:
    # No calendar covers MeV-UED; its bars start early.
    return [s for s in grid.slots if s.proposal_id and s.beam != Beam.MEV_UED]


def discrepancy(slot: GridSlot, covered: dict[str, set[Cell]]) -> str | None:
    if slot.proposal_id not in covered:
        return "no_feed_proposal"
    if slot_cells(slot) & covered[slot.proposal_id]:
        return None
    return "no_event_in_slot"


def event_key(event: CalendarEvent) -> tuple:
    return event.calendar, event.start, event.end, event.proposal_id


def partition(
    grids: dict[str, Grid], events: list[CalendarEvent]
) -> tuple[dict[str, Schedule], list[dict]]:
    windows = []
    proposals = defaultdict(list)
    for cycle, grid in grids.items():
        printed = xray_slots(grid)
        first = min(slot.first_day for slot in printed)
        window = (cycle, first, max(slot.last_day for slot in printed))
        windows.append(window)
        for proposal in {slot.proposal_id for slot in printed}:
            proposals[proposal].append(window)

    slots = Counter(map(event_key, events))
    assigned = defaultdict(list)
    unassigned = []
    for event in events:
        # Past midnight, a night shift keeps its first day.
        days = {event.local_start.date(), *(cell.day for cell in event_cells(event))}
        proposal = event.proposal_id
        candidates = windows if proposal is None else proposals.get(proposal, [])
        # A single label can span several shifts.
        eligible = [
            cycle
            for cycle, first, last in candidates
            if any(
                first <= day <= last and day.replace(day=1) in grids[cycle].months
                for day in days
            )
        ]
        if slots[event_key(event)] > 1:
            reason = "duplicate_event"
        elif not candidates:
            reason = "no_pdf_proposal"
        elif not eligible:
            reason = "outside_grid"
        elif len(eligible) > 1:
            reason = "ambiguous_cycle"
        else:
            assigned[eligible[0]].append(event)
            continue
        unassigned.append({"reason": reason, "event": event.model_dump(mode="json")})
    schedules = {
        cycle: build_schedule(cycle, grid, assigned[cycle])
        for cycle, grid in grids.items()
        if assigned[cycle]
    }
    return schedules, unassigned


def compare(
    grids: dict[str, Grid], events: list[CalendarEvent]
) -> tuple[dict[str, Schedule], dict]:
    schedules, unassigned = partition(grids, events)
    covered = defaultdict(set)
    for event in events:
        covered[event.proposal_id].update(event_cells(event))
    summary = {}
    differences = []
    for cycle, grid in grids.items():
        printed = xray_slots(grid)
        matched = 0
        for slot in printed:
            reason = discrepancy(slot, covered)
            if reason is None:
                matched += 1
            else:
                differences.append(
                    {
                        "cycle": cycle,
                        "first_day": slot.first_day.isoformat(),
                        "last_day": slot.last_day.isoformat(),
                        "shift": slot.shift,
                        "proposal_id": slot.proposal_id,
                        "reason": reason,
                    }
                )
        candidates = schedules[cycle].events if cycle in schedules else []
        summary[cycle] = {
            "first_day": min(slot.first_day for slot in printed).isoformat(),
            "last_day": max(slot.last_day for slot in printed).isoformat(),
            "pdf_slots": len(printed),
            "slots_with_events": matched,
            "candidates": len(candidates),
            "date_only": sum(
                event.cycle_evidence == CycleEvidence.DATE_ONLY for event in candidates
            ),
        }
    report = {
        "feed_events": len(events),
        "cycles": summary,
        "pdf_discrepancies": differences,
        "unassigned": unassigned,
    }
    return schedules, report


def main(root: Path = ROOT) -> None:
    output = root / "review"
    if output.exists():
        raise SystemExit("Move the previous review directory before regenerating")
    history = HistoryConfig.model_validate_json(
        (root / "lcls/history.json").read_bytes()
    )
    active = ActiveConfig.model_validate_json((root / "lcls/active.json").read_bytes())
    start = datetime.combine(history.start, time.min, PACIFIC)
    end = datetime.combine(history.end_exclusive, time.min, PACIFIC)
    if history.end_exclusive > active.start or active.cycle in history.cycles:
        raise ValueError("History intersects the active cycle")
    grids = {
        cycle: fetch_grid(cycle, source) for cycle, source in history.cycles.items()
    }
    events = fetch_events(active.calendars, start, end)
    schedules, report = compare(grids, events)
    output.mkdir()
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    empty = sorted(grids.keys() - schedules.keys())
    if empty:
        raise SystemExit(
            f"No candidates for {', '.join(empty)}; see review/report.json"
        )
    for name, schedule in schedules.items():
        for event in schedule.events:
            event.quality_flags.extend(history.instrument_flags.get(event.id, []))
        (output / f"{name}.json").write_text(schedule.model_dump_json(indent=2) + "\n")
    print(f"{len(events)} events, {len(report['unassigned'])} unassigned")
    print(
        f"{len(report['pdf_discrepancies'])} PDF discrepancies; see review/report.json"
    )


if __name__ == "__main__":
    main()
