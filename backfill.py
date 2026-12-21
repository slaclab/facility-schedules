import json
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

from models import (
    PACIFIC,
    ROOT,
    ActiveConfig,
    CalendarEvent,
    CycleEvidence,
    HistoryConfig,
    Schedule,
)
from sources import Grid, fetch_grid
from sync import build_schedule, fetch_events


def discrepancy(day: date, shifts: set[str], starts: list[datetime]) -> str | None:
    if not starts:
        return "no_feed_proposal"
    if any(t.date() == day for t in starts):
        return None
    if "NIGHT" in shifts and any(
        t.date() == day + timedelta(days=1) and t.hour < 6 for t in starts
    ):
        return "after_midnight"
    if any(abs((t.date() - day).days) == 1 for t in starts):
        return "adjacent_day"
    return "other_date"


def slot(event: CalendarEvent) -> tuple:
    return event.calendar, event.start, event.end, event.proposal_id


def partition(
    grids: dict[str, Grid], events: list[CalendarEvent]
) -> tuple[dict[str, Schedule], list[dict]]:
    windows = []
    proposals = defaultdict(list)
    for cycle, grid in grids.items():
        days = [day for day, _ in grid.pairs]
        window = (cycle, min(days), max(days))
        windows.append(window)
        for proposal in {pid for _, pid in grid.pairs}:
            proposals[proposal].append(window)

    slots = Counter(map(slot, events))
    assigned = defaultdict(list)
    unassigned = []
    for event in events:
        day = event.local_start.date()
        proposal = event.proposal_id
        candidates = windows if proposal is None else proposals.get(proposal, [])
        # A single label can span several shifts.
        eligible = [
            cycle
            for cycle, first, last in candidates
            if first <= day <= last and day.replace(day=1) in grids[cycle].months
        ]
        if slots[slot(event)] > 1:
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
    starts = defaultdict(list)
    for event in events:
        starts[event.proposal_id].append(event.local_start)
    summary = {}
    differences = []
    for cycle, grid in grids.items():
        matched = 0
        for (day, proposal), shifts in sorted(grid.pairs.items()):
            reason = discrepancy(day, shifts, starts[proposal])
            if reason is None:
                matched += 1
            else:
                differences.append(
                    {
                        "cycle": cycle,
                        "date": day.isoformat(),
                        "proposal_id": proposal,
                        "shifts": sorted(shifts),
                        "reason": reason,
                    }
                )
        candidates = schedules[cycle].events if cycle in schedules else []
        summary[cycle] = {
            "first_label": min(grid.pairs)[0].isoformat(),
            "last_label": max(grid.pairs)[0].isoformat(),
            "pdf_pairs": len(grid.pairs),
            "same_day": matched,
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
