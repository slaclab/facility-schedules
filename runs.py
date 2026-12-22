from evidence import label_events
from grids import parse_grid
from models import Cycle, PrintedRun, Run, ScheduleEvent, ScheduleSource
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
    resplit_names(archive)
    hold_new_people(archive)


if __name__ == "__main__":
    main()
