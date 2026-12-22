import json
from datetime import UTC, date, datetime
from uuid import NAMESPACE_URL, uuid5

import recurring_ical_events
from icalendar import Calendar, Event, vDDDTypes

from models import CalendarEvent, CalendarName, instrument
from proposals import title_proposal
from web import download

GOOGLE_DOMAIN = "group.calendar.google.com"
SINGLE_FIELDS = {
    "UID",
    "SUMMARY",
    "DTSTART",
    "DTEND",
    "LAST-MODIFIED",
    "RECURRENCE-ID",
    "RRULE",
    "STATUS",
    "DTSTAMP",
    "CREATED",
    "SEQUENCE",
}
# Google's feeds have none of these; reading them wrongly would misdate beamtime.
UNSUPPORTED_FIELDS = ("DURATION", "RDATE")
# Error messages name only these, since other text can be private.
KNOWN_FIELDS = SINGLE_FIELDS | {"EXDATE", *UNSUPPORTED_FIELDS}

# A calendar entry and, for one occurrence of a series, its original start.
Occurrence = tuple[str, date | None]


def utc(instant: date, label: str, field: str) -> datetime:
    if not isinstance(instant, datetime) or instant.tzinfo is None:
        raise ValueError(f"{label}: {field} requires a UTC offset")
    return instant.astimezone(UTC)


def occurrence(event: Event, calendar: str) -> Occurrence:
    original = event.RECURRENCE_ID
    if isinstance(original, datetime):
        original = utc(original, calendar, "RECURRENCE-ID")
    return event.uid, original


def check_syntax(feed: Calendar, calendar: str) -> None:
    for part in feed.walk():
        if not part.errors:
            continue
        field = part.errors[0][0]
        if field not in KNOWN_FIELDS:
            field = "unknown property"
        # The start finds the event in Google Calendar.
        start = part.get("DTSTART")
        first = start.dt if isinstance(start, vDDDTypes) else None
        label = calendar
        if isinstance(first, datetime) and first.tzinfo is not None:
            label += f" {first.astimezone(UTC).isoformat()}"
        raise ValueError(f"{label}: invalid iCalendar component ({field})")


def is_cancelled(event: Event) -> bool:
    return event.get("STATUS", "").strip().upper() == "CANCELLED"


def drop_cancelled(feed: Calendar) -> None:
    """Drops cancelled events and series; keeps a series' cancelled occurrences.

    Expansion needs those to leave the occurrence out of the series.
    """
    cancelled = {
        event.uid
        for event in feed.events
        if is_cancelled(event) and not event.RECURRENCE_ID
    }
    feed.subcomponents = [
        part
        for part in feed.subcomponents
        if not isinstance(part, Event) or part.uid not in cancelled
    ]
    for event in feed.events:
        # Expansion ignores an occurrence without a start.
        if is_cancelled(event) and "DTSTART" not in event:
            event["DTSTART"] = event["RECURRENCE-ID"]


def check_recurrence(event: Event, calendar: str) -> None:
    for rule in event.rrules:
        if len(rule.get("FREQ", [])) != 1 or ("UNTIL" in rule and "COUNT" in rule):
            raise ValueError(f"{calendar}: invalid RRULE")
        for key in ("COUNT", "INTERVAL"):
            if key in rule and (len(rule[key]) != 1 or rule[key][0] <= 0):
                raise ValueError(f"{calendar}: invalid RRULE {key}")
        if isinstance(event.DTSTART, datetime):
            for until in rule.get("UNTIL", []):
                utc(until, calendar, "UNTIL")
    if isinstance(event.DTSTART, datetime):
        for excluded in event.exdates:
            utc(excluded, calendar, "EXDATE")


def check_event(event: Event, calendar: str) -> None:
    duplicates = [f for f in sorted(SINGLE_FIELDS) if isinstance(event.get(f), list)]
    if duplicates:
        raise ValueError(f"{calendar}: duplicate {duplicates[0]}")
    for field in UNSUPPORTED_FIELDS:
        if field in event:
            raise ValueError(f"{calendar}: unsupported {field}")
    # One override can change every later occurrence.
    if "RECURRENCE-ID" in event and "RANGE" in event["RECURRENCE-ID"].params:
        raise ValueError(f"{calendar}: unsupported RANGE")
    if not event.uid.strip():
        raise ValueError(f"{calendar}: missing event UID")
    if is_cancelled(event):
        return
    first, last = event.DTSTART, event.DTEND
    if first is None or last is None:
        raise ValueError(f"{calendar}: missing DTSTART or DTEND")
    if isinstance(first, datetime) != isinstance(last, datetime):
        raise ValueError(f"{calendar}: DTEND and DTSTART must have matching types")
    # Expansion would swap reversed endpoints.
    if isinstance(first, datetime):
        start = utc(first, calendar, "DTSTART")
        if utc(last, calendar, "DTEND") < start:
            raise ValueError(f"{calendar} {start.isoformat()}: DTEND precedes DTSTART")
    check_recurrence(event, calendar)


def fetch_calendar(calendar: str, source: str) -> Calendar:
    data = download(
        f"https://calendar.google.com/calendar/ical/{source}%40{GOOGLE_DOMAIN}/public/basic.ics",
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
    check_syntax(feed, calendar)
    return feed


def calendar_events(
    calendar: CalendarName, source: str, start: datetime, end: datetime
) -> list[CalendarEvent]:
    feed = fetch_calendar(calendar, source)
    # Expansion keeps only the last of several identical occurrences.
    printed: dict[Occurrence, Event] = {}
    for event in feed.events:
        check_event(event, calendar)
        key = occurrence(event, calendar)
        if key in printed:
            raise ValueError(f"{calendar}: duplicate occurrence")
        printed[key] = event
    drop_cancelled(feed)
    # Expansion gives single events a recurrence ID too.
    series = {event.uid for event in feed.events if event.rrules or event.RECURRENCE_ID}
    try:
        expanded = recurring_ical_events.of(feed).between(start, end)
    except (ValueError, TypeError, KeyError):
        raise ValueError(f"{calendar}: invalid recurrence or event dates") from None

    events = []
    for item in expanded:
        # All-day events are not beamtime.
        if not isinstance(item, Event) or not isinstance(item.start, datetime):
            continue
        if is_cancelled(item):
            continue
        first = utc(item.start, calendar, "DTSTART")
        if not start <= first < end:
            continue
        label = f"{calendar} {first.isoformat()}"
        uid, original = occurrence(item, label)
        if uid not in series:
            original = None
        # RFC 5545 3.8.5.3: an occurrence lasts as many hours as its series' first.
        template = printed.get((uid, original)) or printed[uid, None]
        last = first + (
            utc(template.end, label, "DTEND") - utc(template.start, label, "DTSTART")
        )
        if last == first:
            continue
        if item.LAST_MODIFIED is None:
            raise ValueError(f"{label}: missing LAST-MODIFIED")
        name = [
            f"{source}@{GOOGLE_DOMAIN}",
            uid,
            original.isoformat() if original else None,
        ]
        events.append(
            CalendarEvent(
                id=uuid5(NAMESPACE_URL, json.dumps(name)),
                calendar=calendar,
                instrument=instrument(calendar, first),
                proposal_id=title_proposal(item.summary or ""),
                start=first,
                end=last,
                last_modified=item.LAST_MODIFIED,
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
