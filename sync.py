from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date, datetime

from calendars import fetch_events
from evidence import cycle_period, event_cells, event_days, first_slot, label_events
from models import (
    PACIFIC,
    CalendarEvent,
    CalendarName,
    Cycle,
    PrintedRun,
    Run,
    ScheduleCycles,
    midnight,
    run_number,
)
from page import fetch_listing
from rosters import hold_new_people, resplit_names
from runs import fetch_run, with_events
from store import Archive


def xray_cycles(archive: Archive) -> ScheduleCycles:
    cycles = archive.xray_cycles.read()
    listed = {period.name: period for period in cycles.cycles}
    # A new run goes last.
    for run in archive.runs.all():
        listed[run.cycle] = cycle_period(run)
    return ScheduleCycles(name=cycles.name, cycles=list(listed.values()))


def owning_cycle(event: CalendarEvent, runs: Sequence[PrintedRun]) -> Cycle | None:
    """Cuts a month several grids print where the newer run's beamtime starts.

    June:   ...older run's shifts... | newer run's first slot ...
    owner:  older                    | newer, if the event's last shift reaches it
    """
    days = event_days(event)
    printing = [
        run
        for run in sorted(runs, key=lambda run: run_number(run.cycle))
        if event.local_start.date() in run.grid.window
        and any(map(run.grid.prints, days))
    ]
    if not printing:
        return None
    last = max(event_cells(event))
    owner, *newer = printing
    for run in newer:
        start = first_slot(run.grid)
        if start and start <= last:
            owner = run
    return owner.cycle


def check_lost(
    previous: Run, events: list[CalendarEvent], fetched: list[CalendarEvent]
) -> None:
    """Fails when a calendar or the whole run went empty since the last refresh."""
    cycle = previous.cycle
    # An outage looks the same as a cleared calendar, so a person decides.
    way_out = f"If that is right, set events to [] in lcls/xray/{cycle}.json on main"
    still_listed = {event.id for event in fetched}
    moved = {e.calendar for e in previous.events if e.id in still_listed}
    kept = {event.calendar for event in events}
    lost = {e.calendar for e in previous.events} - kept - moved
    if lost:
        raise ValueError(
            f"Previously populated calendars now empty: {sorted(lost)}. {way_out}"
        )
    if previous.events and not events:
        raise ValueError(f"{cycle} has no events left. {way_out}")


def refresh(
    archive: Archive,
    calendars: dict[CalendarName, str],
    runs: Sequence[PrintedRun],
    today: date,
) -> None:
    """Rewrites each run whose last month isn't over.

    Ended runs stay in `runs` to keep their share of a common month.
    """
    # Calendars fill ahead, so a run refreshes before it starts.
    current = [run for run in runs if today < run.grid.window.end_exclusive]
    fetched = fetch_events(
        calendars,
        midnight(min(run.grid.window.start for run in current)),
        midnight(max(run.grid.window.end_exclusive for run in current)),
    )
    owned: dict[Cycle | None, list[CalendarEvent]] = defaultdict(list)
    for event in fetched:
        owned[owning_cycle(event, runs)].append(event)

    for run in current:
        events = owned[run.cycle]
        if previous := archive.runs.find(run.cycle):
            check_lost(previous, events, fetched)
        archive.runs.save(with_events(run, label_events(run.grid, events)))

        unmatched = sum(event.proposal_id is None for event in events)
        print(
            f"{run.cycle}: {len(events)} events, {unmatched} without a unique proposal"
        )
        counts = Counter(event.calendar for event in events)
        for calendar in sorted(calendars):
            print(f"{calendar}: {counts[calendar]}")


def main(archive: Archive | None = None, today: date | None = None) -> None:
    archive = archive or Archive()
    today = today or datetime.now(PACIFIC).date()
    listing = fetch_listing()
    committed = archive.runs.all()
    last = committed[-1].cycle
    if run_number(listing.cycle) < run_number(last):
        raise ValueError(f"Schedules page lists {listing.cycle} after {last}")
    newest = fetch_run(listing.cycle, listing.source.url)
    if today >= newest.grid.window.end_exclusive:
        raise ValueError(f"No schedule PDF after {newest.cycle}, which has ended")
    earlier = [run for run in committed if run.cycle != newest.cycle]
    refresh(archive, listing.calendars, [*earlier, newest], today)
    resplit_names(archive)
    hold_new_people(archive)
    archive.xray_cycles.save(xray_cycles(archive))


if __name__ == "__main__":
    main()
