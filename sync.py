import json
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import NamedTuple
from uuid import NAMESPACE_URL, UUID, uuid5

import recurring_ical_events
from icalendar import Calendar, Event, vDDDTypes

from models import (
    LCLS,
    PACIFIC,
    PDF_ROOT,
    ActiveConfig,
    Beam,
    CalendarEvent,
    CalendarName,
    CycleEvidence,
    CyclePeriod,
    Grid,
    GridSlot,
    GridSource,
    QualityFlag,
    Roster,
    Schedule,
    ScheduleCycles,
    ScheduleEvent,
    Shift,
    instrument,
)
from rosters import fetch_roster, hold_new_people, save_rosters
from sources import (
    PROPOSAL,
    SCHEDULES,
    download,
    fetch_grid,
    parse_schedules,
    save,
)

# Shifts start at 06:00 or 09:00; these split both.
DAY_START = time(7, 30)
NIGHT_START = time(19, 30)

SINGLE_FIELDS = {
    "UID",
    "SUMMARY",
    "STATUS",
    "DTSTART",
    "DTEND",
    "DURATION",
    "LAST-MODIFIED",
    "RECURRENCE-ID",
    "RRULE",
    "DTSTAMP",
    "CREATED",
    "SEQUENCE",
}


def proposal_id(summary: str) -> str | None:
    ids = {match.upper().replace("-", "") for match in PROPOSAL.findall(summary)}
    return ids.pop() if len(ids) == 1 else None


def utc(instant: date, label: str, field: str) -> datetime:
    if not isinstance(instant, datetime) or instant.tzinfo is None:
        raise ValueError(f"{label}: {field} requires a UTC offset")
    return instant.astimezone(UTC)


def intersecting_ids(events: list[CalendarEvent]) -> set[UUID]:
    running: dict[CalendarName, list[CalendarEvent]] = defaultdict(list)
    intersecting = set()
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


def slot_cells(slot: GridSlot) -> set[Cell]:
    days = (slot.last_day - slot.first_day).days + 1
    return {
        Cell(slot.first_day + timedelta(days=offset), slot.shift)
        for offset in range(days)
    }


def grid_cells(grid: Grid) -> dict[Cell, list[GridSlot]]:
    cells = defaultdict(list)
    for slot in grid.slots:
        for cell in slot_cells(slot):
            cells[cell].append(slot)
    return cells


def xray_slots(grid: Grid) -> list[GridSlot]:
    # No calendar covers MeV-UED; its bars start early.
    return [s for s in grid.slots if s.proposal_id and s.beam != Beam.MEV_UED]


def build_schedule(cycle: str, grid: Grid, events: list[CalendarEvent]) -> Schedule:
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
        cycle=cycle,
        timezone="America/Los_Angeles",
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


def cycle_period(schedule: Schedule, grid: Grid, proposals: set[str]) -> CyclePeriod:
    agreed = [
        event
        for event in schedule.events
        if event.proposal_id in proposals
        and event.cycle_evidence == CycleEvidence.PDF_DATE
    ]
    if not agreed:
        return CyclePeriod(name=schedule.cycle)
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
        return CyclePeriod(name=schedule.cycle)
    return CyclePeriod(
        name=schedule.cycle,
        start_time=cell_bounds(first, opening)[0],
        end_time=cell_bounds(last, closing)[1],
    )


def run_number(cycle: str) -> int:
    return int(cycle.removeprefix("run"))


def xray_cycles(directory: Path) -> ScheduleCycles:
    path = directory / "xray/cycles.json"
    cycles = ScheduleCycles.model_validate_json(path.read_bytes())
    listed = {cycle.name for cycle in cycles.cycles}
    # A new run's first snapshot adds it.
    new = sorted(
        (p.stem for p in directory.glob("run*.json") if p.stem not in listed),
        key=run_number,
    )
    periods = []
    for cycle in [*cycles.cycles, *(CyclePeriod(name=name) for name in new)]:
        schedule = directory / f"{cycle.name}.json"
        grid = directory / "grids" / f"{cycle.name}.json"
        roster = directory / "rosters" / f"{cycle.name}.json"
        if schedule.exists() and grid.exists() and roster.exists():
            entries = Roster.model_validate_json(roster.read_bytes()).entries
            proposals = {entry.proposal_id for entry in entries if entry.proposal_id}
            cycle = cycle_period(
                Schedule.model_validate_json(schedule.read_bytes()),
                Grid.model_validate_json(grid.read_bytes()),
                proposals,
            )
        periods.append(cycle)
    return ScheduleCycles(name=cycles.name, cycles=periods)


def validate_recurrence(event: Event, calendar: str) -> None:
    rule = event.get("RRULE", {})
    if "RRULE" in event:
        if len(rule.get("FREQ", [])) != 1 or ("UNTIL" in rule and "COUNT" in rule):
            raise ValueError(f"{calendar}: invalid RRULE")
        for key in ("COUNT", "INTERVAL"):
            if key in rule and (len(rule[key]) != 1 or rule[key][0] <= 0):
                raise ValueError(f"{calendar}: invalid RRULE {key}")
    if not isinstance(event["DTSTART"].dt, datetime):
        return
    for until in rule.get("UNTIL", []):
        utc(until, calendar, "UNTIL")
    for excluded in event.exdates:
        utc(excluded, calendar, "EXDATE")
    for start, end in event.rdates:
        first = utc(start, calendar, "RDATE")
        if end is not None and utc(end, calendar, "RDATE") < first:
            raise ValueError(f"{calendar}: reversed RDATE period")


def validate_dates(event: Event, calendar: str) -> None:
    # Expansion may swap or infer endpoints.
    first = event["DTSTART"].dt
    if "DTEND" in event and isinstance(first, datetime) != isinstance(
        event["DTEND"].dt, datetime
    ):
        raise ValueError(f"{calendar}: DTEND and DTSTART must have matching types")
    if "DURATION" in event and event["DURATION"].dt < timedelta(0):
        raise ValueError(f"{calendar}: negative DURATION")
    if not isinstance(first, datetime):
        return
    first = utc(first, calendar, "DTSTART")
    label = f"{calendar} {first.isoformat()}"
    try:
        last = event.end
    except (ValueError, TypeError):
        raise ValueError(f"{label}: invalid DTEND or DURATION") from None
    if utc(last, label, "DTEND") < first:
        raise ValueError(f"{label}: DTEND precedes DTSTART")


def fetch_calendar(calendar: str, source: str) -> Calendar:
    data = download(
        f"https://calendar.google.com/calendar/ical/{source}%40group.calendar.google.com/public/basic.ics",
        calendar,
        "text/calendar",
    )
    try:
        feed = Calendar.from_ical(data)
    except ValueError:
        # Parser errors can include private notes.
        raise ValueError(f"{calendar}: malformed iCalendar feed") from None
    if not isinstance(feed, Calendar):
        raise TypeError(f"{calendar}: invalid iCalendar component")
    for part in feed.walk():
        if not part.errors:
            continue
        field = part.errors[0][0]
        if field not in SINGLE_FIELDS and field not in {"RDATE", "EXDATE"}:
            field = "unknown property"
        value = part.get("DTSTART")
        start = value.dt if isinstance(value, vDDDTypes) else None
        label = calendar
        if isinstance(start, datetime) and start.tzinfo is not None:
            label += f" {start.astimezone(UTC).isoformat()}"
        raise ValueError(f"{label}: invalid iCalendar component ({field})")

    # Expansion can silently coalesce duplicate exceptions.
    seen = set()
    cancelled = set()
    for event in feed.walk("VEVENT"):
        duplicates = sorted(
            field for field in SINGLE_FIELDS if isinstance(event.get(field), list)
        )
        if duplicates:
            raise ValueError(f"{calendar}: duplicate {duplicates[0]}")
        if not str(event.get("UID", "")).strip():
            raise ValueError(f"{calendar}: missing event UID")
        original = event.get("RECURRENCE-ID")
        recurrence = original.dt if original else None
        if isinstance(recurrence, datetime):
            recurrence = utc(recurrence, calendar, "RECURRENCE-ID")
        identity = (event["UID"], recurrence)
        if identity in seen:
            raise ValueError(f"{calendar}: duplicate occurrence")
        seen.add(identity)
        if event.get("STATUS", "").strip().upper() == "CANCELLED":
            if not original:
                cancelled.add(event["UID"])
            elif "DTSTART" not in event:
                # Keep exceptions to suppress generated occurrences.
                event["DTSTART"] = original
            continue
        if "DTSTART" not in event:
            raise ValueError(f"{calendar}: missing DTSTART")
        validate_dates(event, calendar)
        validate_recurrence(event, calendar)
    if cancelled:
        feed.subcomponents = [
            part
            for part in feed.subcomponents
            if part.name != "VEVENT" or part["UID"] not in cancelled
        ]
    return feed


def occurrence_end(
    item: Event, template: Event, first: datetime, label: str
) -> datetime:
    # Explicit periods override the series duration.
    for start, end in template.rdates:
        if end is not None and utc(start, label, "RDATE") == first:
            return utc(end, label, "RDATE")
    if "DURATION" in template:
        # Days are nominal; hours are elapsed.
        duration = template["DURATION"].dt
        if not duration.days:
            return first + duration
        day = item.start + timedelta(days=duration.days)
        return utc(day, label, "DTSTART") + timedelta(seconds=duration.seconds)
    if "DTEND" in template:
        # RFC 5545 3.8.5.3: preserve elapsed time.
        return first + (
            utc(template.end, label, "DTEND") - utc(template.start, label, "DTSTART")
        )
    return utc(item.end, label, "DTEND")


def calendar_events(
    calendar: CalendarName, source: str, start: datetime, end: datetime
) -> list[CalendarEvent]:
    feed = fetch_calendar(calendar, source)
    try:
        occurrences = recurring_ical_events.of(
            feed, keep_recurrence_attributes=True
        ).between(start, end)
    except (ValueError, TypeError, KeyError):
        raise ValueError(f"{calendar}: invalid recurrence or event dates") from None

    # Expansion synthesizes recurrence IDs for singles.
    series = set()
    templates = {}
    for event in feed.walk("VEVENT"):
        uid = str(event["UID"])
        if any(key in event for key in ("RRULE", "RDATE", "RECURRENCE-ID")):
            series.add(uid)
        recurrence = event.get("RECURRENCE-ID")
        templates[uid, recurrence.dt if recurrence else None] = event

    events = []
    for item in occurrences:
        if item.get("STATUS", "").strip().upper() == "CANCELLED" or not isinstance(
            item.start, datetime
        ):
            continue
        first = utc(item.start, calendar, "DTSTART")
        if not start <= first < end:
            continue
        label = f"{calendar} {first.isoformat()}"
        uid = str(item["UID"])
        recurrence = item["RECURRENCE-ID"].dt if uid in series else None
        original = (
            utc(recurrence, label, "RECURRENCE-ID").isoformat()
            if recurrence is not None
            else None
        )
        # Range overrides carry their own endpoints.
        template = templates.get((uid, recurrence), item)
        if "RRULE" in item or "RDATE" in item:
            template = templates[uid, None]
        last = occurrence_end(item, template, first, label)
        if last == first:
            continue
        key = json.dumps([f"{source}@group.calendar.google.com", uid, original])
        if "LAST-MODIFIED" not in item:
            raise ValueError(f"{label}: missing LAST-MODIFIED")
        events.append(
            CalendarEvent(
                id=uuid5(NAMESPACE_URL, key),
                calendar=calendar,
                instrument=instrument(calendar, first),
                proposal_id=proposal_id(str(item.get("SUMMARY", ""))),
                start=first,
                end=last,
                last_modified=utc(item["LAST-MODIFIED"].dt, label, "LAST-MODIFIED"),
            )
        )
    return events


def fetch_events(
    calendars: dict[CalendarName, str], start: datetime, end: datetime
) -> list[CalendarEvent]:
    events = []
    for calendar, source in calendars.items():
        events.extend(calendar_events(calendar, source, start, end))
    return sorted(
        events,
        key=lambda e: (
            e.start,
            e.calendar,
            e.end,
            e.proposal_id or "",
            e.id,
        ),
    )


def first_slot(grid: Grid) -> Cell | None:
    # Commissioning counts. Cells sort by day, then "day" before "night".
    xray = [slot for slot in grid.slots if slot.beam != Beam.MEV_UED]
    return min((Cell(slot.first_day, slot.shift) for slot in xray), default=None)


def in_printed_month(event: CalendarEvent, grid: Grid) -> bool:
    # A night shift past midnight keeps its first day's month.
    days = {event.local_start.date(), *(cell.day for cell in event_cells(event))}
    return any(day.replace(day=1) in grid.months for day in days)


def fetches(grid: Grid, event: CalendarEvent) -> bool:
    day = event.local_start.date()
    return grid.months[0] <= day < month_after(grid.months[-1])


def owning_cycle(event: CalendarEvent, grid: Grid, others: list[Grid]) -> str:
    """Cuts a month several grids print where the newer run's beamtime starts.

    June:   ...older run's shifts... | newer run's first slot ...
    owner:  older                    | newer, if the event's last shift reaches it
    """
    last = max(event_cells(event))
    rivals = [
        other
        for other in others
        if fetches(other, event) and in_printed_month(event, other)
    ]
    oldest, *newer = sorted([grid, *rivals], key=lambda g: run_number(g.cycle))
    owner = oldest
    for run in newer:
        start = first_slot(run)
        if start and start <= last:
            owner = run
    return owner.cycle


def refresh(
    config: ActiveConfig, directory: Path, grid: Grid, others: list[Grid]
) -> Path | None:
    """Rewrites one run's snapshot and grid; `others` are the other runs' grids."""
    cycle = config.cycle
    start = datetime.combine(config.start, time.min, PACIFIC)
    end = datetime.combine(config.end_exclusive, time.min, PACIFIC)
    fetched = fetch_events(config.calendars, start, end)
    events = [
        event
        for event in fetched
        if in_printed_month(event, grid) and owning_cycle(event, grid, others) == cycle
    ]
    path = directory / f"{cycle}.json"
    if path.exists():
        previous = Schedule.model_validate_json(path.read_bytes())
        if previous.cycle != cycle:
            raise ValueError(f"{path.name}: unexpected snapshot cycle")
        # An outage looks the same as a cleared calendar, so a person decides.
        way_out = f"If that is right, delete lcls/{path.name} on main"
        still_listed = {event.id for event in fetched}
        moved = {e.calendar for e in previous.events if e.id in still_listed}
        kept = {event.calendar for event in events}
        lost = {e.calendar for e in previous.events} - kept - moved
        if lost:
            raise ValueError(
                f"Previously populated calendars now empty: {sorted(lost)}. {way_out}"
            )
        if not events:
            raise ValueError(f"{cycle} has no events left. {way_out}")
    # A new run's PDF can precede its calendar events.
    if not events:
        print(f"{cycle}: no events yet")
        return None
    schedule = build_schedule(cycle, grid, events)

    counts = Counter(event.calendar for event in events)
    unmatched = sum(event.proposal_id is None for event in events)
    print(f"{cycle}: {len(events)} events, {unmatched} without a unique proposal")
    for calendar in sorted(config.calendars):
        print(f"{calendar}: {counts[calendar]}")
    save(path, schedule)
    (directory / "grids").mkdir(exist_ok=True)
    save(directory / "grids" / f"{cycle}.json", grid)
    return path


def month_after(month: date) -> date:
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def cycle_config(grid: Grid, calendars: dict[CalendarName, str]) -> ActiveConfig:
    return ActiveConfig(
        cycle=grid.cycle,
        pdf=grid.source.schedule.removeprefix(PDF_ROOT),
        start=grid.months[0],
        end_exclusive=month_after(grid.months[-1]),
        calendars=calendars,
    )


def main(directory: Path = LCLS, today: date | None = None) -> None:
    today = today or datetime.now(PACIFIC).date()
    page = download(SCHEDULES, "schedules page", "text/html").decode()
    listing = parse_schedules(page)
    active_path = directory / "active.json"
    active = ActiveConfig.model_validate_json(active_path.read_bytes())
    if run_number(listing.cycle) < run_number(active.cycle):
        raise ValueError(f"Schedules page lists {listing.cycle} after {active.cycle}")
    grid = fetch_grid(listing.cycle, GridSource(pdf=listing.pdf))
    newest = cycle_config(grid, listing.calendars)
    if today >= newest.end_exclusive:
        raise ValueError(f"No schedule PDF after {newest.cycle}, which has ended")
    earlier = [
        Grid.model_validate_json(path.read_bytes())
        for path in sorted((directory / "grids").glob("run*.json"))
        if path.stem != newest.cycle
    ]
    # Calendars fill ahead, so runs refresh early and through their last month.
    grids = [*earlier, grid]
    for cycle_grid in grids:
        if today < month_after(cycle_grid.months[-1]):
            config = cycle_config(cycle_grid, listing.calendars)
            # Ended runs keep their share of a common month.
            others = [other for other in grids if other is not cycle_grid]
            refresh(config, directory, cycle_grid, others)
    # The newest run becomes active with its first snapshot.
    if (directory / f"{newest.cycle}.json").exists():
        save_rosters(directory / "rosters", [fetch_roster(newest.cycle, newest)])
        hold_new_people(directory)
        save(active_path, newest)
    save(directory / "xray/cycles.json", xray_cycles(directory))


if __name__ == "__main__":
    main()
