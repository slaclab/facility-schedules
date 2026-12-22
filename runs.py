from evidence import cycle_period, label_events
from grids import parse_grid
from models import (
    Cycle,
    CyclePeriod,
    PrintedRun,
    Run,
    ScheduleCycles,
    ScheduleEvent,
    ScheduleSource,
)
from rosters import hold_new_people, parse_roster, resplit_names
from store import Archive
from web import download


def fetch_run(cycle: Cycle, url: str) -> PrintedRun:
    data = download(url, cycle, "application/pdf")
    grid = parse_grid(data)
    if not any(slot.proposal_id for slot in grid.slots):
        raise ValueError(f"{cycle}: no proposals in the grid")
    return PrintedRun(
        schema_version=1,
        facility="lcls",
        cycle=cycle,
        source=ScheduleSource(schedule=url),
        grid=grid,
        roster=parse_roster(data),
    )


def with_events(printed: PrintedRun, events: list[ScheduleEvent]) -> Run:
    return Run(
        schema_version=1,
        facility="lcls",
        cycle=printed.cycle,
        source=printed.source,
        grid=printed.grid,
        roster=printed.roster,
        timezone="America/Los_Angeles",
        events=events,
    )


def xray_cycles(archive: Archive) -> ScheduleCycles:
    cycles = archive.xray_cycles.read()
    listed = {period.name: period for period in cycles.cycles}
    # A new run goes last.
    for run in archive.runs.all():
        if run.events:
            listed[run.cycle] = cycle_period(run)
        else:
            # A run whose events were emptied by hand keeps its dates.
            listed.setdefault(run.cycle, CyclePeriod(name=run.cycle))
    return ScheduleCycles(name=cycles.name, cycles=list(listed.values()))


def save_derived(archive: Archive) -> None:
    """Rewrites what the runs together determine: names, people, cycle dates."""
    resplit_names(archive)
    hold_new_people(archive)
    archive.xray_cycles.save(xray_cycles(archive))


def main(archive: Archive | None = None) -> None:
    """Reads every run's PDF again and compares its committed events with it.

    A changed PDF in history.json replaces the run's own.
    """
    archive = archive or Archive()
    history = archive.history.read()
    for run in archive.runs.all():
        pin = history.cycles.get(run.cycle)
        printed = fetch_run(run.cycle, pin.url if pin else run.source.schedule)
        events = label_events(printed.grid, run.events, history.instrument_flags)
        archive.runs.save(with_events(printed, events))
        slots, entries = len(printed.grid.slots), len(printed.roster.entries)
        print(f"{run.cycle}: {slots} slots, {entries} roster entries")
    save_derived(archive)


if __name__ == "__main__":
    main()
