from collections import Counter, defaultdict
from datetime import date, datetime
from uuid import UUID

from calendars import fetch_events
from evidence import build_schedule, cycle_period, event_cells, event_days, first_slot
from grids import fetch_grid
from models import (
    PACIFIC,
    ActiveConfig,
    CalendarEvent,
    CalendarName,
    Cycle,
    CyclePeriod,
    Grid,
    Schedule,
    ScheduleCycles,
    midnight,
    run_number,
)
from page import fetch_listing
from rosters import fetch_roster, hold_new_people, save_rosters
from store import Archive


def xray_cycles(archive: Archive) -> ScheduleCycles:
    cycles = archive.xray_cycles.read()
    listed = {period.name: period for period in cycles.cycles}
    # A new run's first snapshot adds it.
    for cycle in archive.schedules.cycles():
        listed.setdefault(cycle, CyclePeriod(name=cycle))
    for cycle in listed:
        schedule = archive.schedules.find(cycle)
        grid = archive.grids.find(cycle)
        roster = archive.rosters.find(cycle)
        if schedule and grid and roster:
            proposals = {row.proposal_id for row in roster.entries if row.proposal_id}
            listed[cycle] = cycle_period(schedule, grid, proposals)
    return ScheduleCycles(name=cycles.name, cycles=list(listed.values()))


def owning_cycle(event: CalendarEvent, grids: list[Grid]) -> Cycle | None:
    """Cuts a month several grids print where the newer run's beamtime starts.

    June:   ...older run's shifts... | newer run's first slot ...
    owner:  older                    | newer, if the event's last shift reaches it
    """
    days = event_days(event)
    printing = [
        grid
        for grid in sorted(grids, key=lambda g: run_number(g.cycle))
        if event.local_start.date() in grid.window and any(map(grid.prints, days))
    ]
    if not printing:
        return None
    last = max(event_cells(event))
    owner, *newer = printing
    for grid in newer:
        start = first_slot(grid)
        if start and start <= last:
            owner = grid
    return owner.cycle


def check_lost(
    previous: Schedule, events: list[CalendarEvent], stored: set[UUID]
) -> None:
    """Fails when a calendar or the whole run went empty since the last refresh."""
    cycle = previous.cycle
    # An outage looks the same as a cleared calendar, so a person decides.
    way_out = f"If that is right, delete lcls/{cycle}.json on main"
    moved = {e.calendar for e in previous.events if e.id in stored}
    kept = {event.calendar for event in events}
    lost = {e.calendar for e in previous.events} - kept - moved
    if lost:
        raise ValueError(
            f"Previously populated calendars now empty: {sorted(lost)}. {way_out}"
        )
    if not events:
        raise ValueError(f"{cycle} has no events left. {way_out}")


def refresh(
    archive: Archive,
    calendars: dict[CalendarName, str],
    grids: list[Grid],
    today: date,
) -> None:
    """Rewrites the snapshot and grid of each run whose last month isn't over.

    Ended runs stay in `grids` to keep their share of a common month.
    """
    # Calendars fill ahead, so a run refreshes before it starts.
    current = [grid for grid in grids if today < grid.window.end_exclusive]
    fetched = fetch_events(
        calendars,
        midnight(min(grid.window.start for grid in current)),
        midnight(max(grid.window.end_exclusive for grid in current)),
    )
    owned: dict[Cycle | None, list[CalendarEvent]] = defaultdict(list)
    for event in fetched:
        owned[owning_cycle(event, grids)].append(event)
    # Events in a month no current run prints are saved nowhere.
    stored = {event.id for grid in current for event in owned[grid.cycle]}

    for grid in current:
        cycle, events = grid.cycle, owned[grid.cycle]
        if previous := archive.schedules.find(cycle):
            check_lost(previous, events, stored)
        # A new run's PDF can precede its calendar events.
        if not events:
            print(f"{cycle}: no events yet")
            continue
        archive.schedules.save(build_schedule(grid, events))
        archive.grids.save(grid)

        unmatched = sum(event.proposal_id is None for event in events)
        print(f"{cycle}: {len(events)} events, {unmatched} without a unique proposal")
        counts = Counter(event.calendar for event in events)
        for calendar in sorted(calendars):
            print(f"{calendar}: {counts[calendar]}")


def main(archive: Archive | None = None, today: date | None = None) -> None:
    archive = archive or Archive()
    today = today or datetime.now(PACIFIC).date()
    listing = fetch_listing()
    active = archive.active.read()
    if run_number(listing.cycle) < run_number(active.cycle):
        raise ValueError(f"Schedules page lists {listing.cycle} after {active.cycle}")
    newest = fetch_grid(listing.cycle, listing.source.url)
    if today >= newest.window.end_exclusive:
        raise ValueError(f"No schedule PDF after {newest.cycle}, which has ended")
    earlier = [grid for grid in archive.grids.all() if grid.cycle != newest.cycle]
    refresh(archive, listing.calendars, [*earlier, newest], today)
    # The newest run becomes active with its first snapshot.
    if archive.schedules.find(newest.cycle):
        save_rosters(archive, [fetch_roster(newest.cycle, listing.source.url)])
        hold_new_people(archive)
        archive.active.save(
            ActiveConfig(
                cycle=newest.cycle,
                pdf=listing.source.pdf,
                start=newest.window.start,
                end_exclusive=newest.window.end_exclusive,
                calendars=listing.calendars,
            )
        )
    archive.xray_cycles.save(xray_cycles(archive))


if __name__ == "__main__":
    main()
