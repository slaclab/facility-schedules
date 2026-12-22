import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from enum import Enum, auto
from itertools import pairwise
from types import MappingProxyType

import pymupdf

from grids import page_words, pinned_pdfs
from models import (
    Category,
    Cycle,
    Identity,
    IdentityMatch,
    People,
    Person,
    Roster,
    RosterEntry,
    ScheduleSource,
    Station,
    station,
)
from proposals import proposal_number
from store import Archive
from web import download


class Column(Enum):
    NUMBER = auto()
    INSTRUMENT = auto()
    SPOKESPERSON = auto()
    CATEGORY = auto()
    TITLE = auto()
    POINT_OF_CONTACT = auto()


HEADERS = {
    "proposal #": Column.NUMBER,
    "prop no": Column.NUMBER,
    "instrument": Column.INSTRUMENT,
    "inst": Column.INSTRUMENT,
    "spokesperson": Column.SPOKESPERSON,
    "category": Column.CATEGORY,
    "title": Column.TITLE,
    "poc": Column.POINT_OF_CONTACT,
}
PARTICLES = {"van", "von", "de", "der", "den", "da", "di", "del", "du", "le", "la"}
# "(SP)", nicknames like "(Alex)", and one unclosed "(SP".
ASIDE = re.compile(r"\([^)]*\)?")
GAP = 4
# Run 25 prints these where a contact is missing.
NOBODY = re.compile(r"#?N/A", re.IGNORECASE)
NO_SPLITS: Mapping[str, str] = MappingProxyType({})


def clean(cell: str | None) -> str:
    text = re.sub(r"-\n", "-", cell or "")
    return re.sub(r"\s+", " ", text).strip()


def bare_name(name: str) -> str:
    return re.sub(r"\s+", " ", ASIDE.sub(" ", name)).strip()


def name_key(name: str) -> str:
    # "Alonso-Mori" and "alonso mori" are one name.
    return " ".join(name.replace("-", " ").casefold().split())


def person(name: str, splits: Mapping[str, str] = NO_SPLITS) -> Person | None:
    if not name or NOBODY.fullmatch(name):
        return None
    bare = bare_name(name)
    if "," in bare:
        family, given = (part.strip() for part in bare.split(",", 1))
    else:
        words = bare.split()
        family_key = splits.get(name_key(bare))
        known = [
            cut
            for cut in range(1, len(words))
            if name_key(" ".join(words[cut:])) == family_key
        ]
        if known:
            cut = known[0]
        else:
            cut = len(words) - 1
            while cut > 1 and words[cut - 1].lower() in PARTICLES:
                cut -= 1
        given, family = " ".join(words[:cut]), " ".join(words[cut:])
    return Person(name=name, given_name=given or None, family_name=family)


def printed_splits(people: Iterable[Person]) -> dict[str, str]:
    """Maps full names to family names, from rows printed "Family, Given"."""
    # "Valdivia Leiva, Maria Pia" in one run splits
    # "Maria Pia Valdivia Leiva" in another.
    splits = {}
    for someone in people:
        if someone.given_name and "," in bare_name(someone.name):
            full = name_key(f"{someone.given_name} {someone.family_name}")
            splits[full] = name_key(someone.family_name)
    return splits


def resplit(roster: Roster, splits: Mapping[str, str]) -> Roster:
    entries = [
        row.model_copy(update={"spokesperson": person(row.spokesperson.name, splits)})
        if row.spokesperson
        else row
        for row in roster.entries
    ]
    return roster.model_copy(update={"entries": entries})


def contact(name: str) -> Person | None:
    if not name or NOBODY.fullmatch(name):
        return None
    words = name.split()
    # POC prints family names; initials separate namesakes: "Lee SX".
    if len(words) > 1 and re.fullmatch(r"[A-Z]{1,3}", words[-1]):
        words = words[:-1]
    return Person(name=name, given_name=None, family_name=" ".join(words))


def roster_station(text: str) -> Station:
    if not text:
        return Station(None)
    found = station(text)
    if found is None:
        raise ValueError(f"Unknown instrument {text}")
    return found


def entry(cells: dict[Column, str]) -> RosterEntry:
    number = cells[Column.NUMBER]
    proposal = proposal_number(number)
    instrument, endstation = roster_station(cells[Column.INSTRUMENT])
    row = RosterEntry(
        proposal_id=proposal,
        activity=None if proposal else number,
        instrument=instrument,
        endstation=endstation,
        spokesperson=person(cells[Column.SPOKESPERSON]),
        title=cells[Column.TITLE],
    )

    # Set only for printed columns, so the JSON leaves out the others.
    if Column.POINT_OF_CONTACT in cells:
        row.point_of_contact = contact(cells[Column.POINT_OF_CONTACT])
    if Column.CATEGORY in cells:
        category = cells[Column.CATEGORY]
        row.category = Category(category) if category else None

    return row


def column_edges(page: pymupdf.Page) -> list[float]:
    bands: list[list[float]] = []
    for x0, x1 in sorted((word.rect.x0, word.rect.x1) for word in page_words(page)):
        if bands and x0 <= bands[-1][1] + GAP:
            bands[-1][1] = max(bands[-1][1], x1)
        else:
            bands.append([x0, x1])
    inner = [(left[1] + right[0]) / 2 for left, right in pairwise(bands)]
    return [bands[0][0] - 1, *inner, bands[-1][1] + 1]


def page_tables(page: pymupdf.Page, **options: object) -> list[pymupdf.table.Table]:
    found = page.find_tables(**options)
    # PyMuPDF prints its own errors and returns None.
    if found is None:
        raise ValueError(f"Could not read tables on {page}")
    return found.tables


def page_rows(page: pymupdf.Page) -> list[list[str]]:
    # Runs 13–17 rule rows but not columns.
    tables = page_tables(page) or page_tables(
        page,
        vertical_strategy="explicit",
        vertical_lines=column_edges(page),
        horizontal_strategy="lines",
    )
    return [[clean(c) for c in row] for t in tables for row in t.extract()]


def parse_roster(data: bytes) -> tuple[list[str], list[RosterEntry]]:
    header: list[str] = []
    columns: list[Column] = []
    entries = []
    with pymupdf.open(stream=data, filetype="pdf") as document:
        for page in document.pages(1):
            for row in page_rows(page):
                if not any(row):
                    continue
                if row[0].lower() in HEADERS:
                    header = row
                    columns = [HEADERS[label.lower()] for label in row]
                    continue
                if len(row) != len(columns):
                    raise ValueError(f"Row width {len(row)} disagrees with header")
                entries.append(entry(dict(zip(columns, row, strict=True))))
    if not entries:
        raise ValueError("No roster rows")
    return header, entries


def fetch_roster(cycle: Cycle, url: str) -> Roster:
    header, entries = parse_roster(download(url, cycle, "application/pdf"))
    return Roster(
        schema_version=1,
        facility="lcls",
        cycle=cycle,
        source=ScheduleSource(schedule=url),
        columns=header,
        entries=entries,
    )


def save_rosters(archive: Archive, fetched: list[Roster]) -> None:
    rosters = {roster.cycle: roster for roster in [*archive.rosters.all(), *fetched]}
    # A new run's splits fix earlier rosters.
    splits = printed_splits(
        row.spokesperson
        for roster in rosters.values()
        for row in roster.entries
        if row.spokesperson
    )
    for roster in rosters.values():
        archive.rosters.save(resplit(roster, splits))
        print(f"{roster.cycle}: {len(roster.entries)} entries")


def hold_new_people(archive: Archive) -> None:
    """Rebuilds the unreviewed entries from the names no reviewed person has.

    Set `match` when editing one, or the next refresh rewrites it.
    """
    people = archive.people.read().people
    reviewed = [p for p in people if p.match != IdentityMatch.UNREVIEWED]
    known = {name for someone in reviewed for name in someone.roster_names}
    printed: dict[str, Person] = {}
    for roster in archive.rosters.all():
        for row in roster.entries:
            # The spokesperson column splits a full name; the contact one doesn't.
            for someone in (row.point_of_contact, row.spokesperson):
                if not someone or someone.name in known:
                    continue
                if someone.given_name or someone.name not in printed:
                    printed[someone.name] = someone
    held = defaultdict(list)
    for name, someone in sorted(printed.items()):
        # "Lee SX" and "Lee JH" may be two people.
        given = someone.given_name or ""
        held[someone.family_name, given, "" if given else name].append(name)
    unreviewed = [
        Identity(
            given_name=given or None,
            family_name=family,
            match=IdentityMatch.UNREVIEWED,
            orcid=None,
            google_scholar=None,
            roster_names=names,
        )
        for (family, given, _), names in sorted(held.items())
    ]
    archive.people.save(
        People(schema_version=1, facility="lcls", people=[*reviewed, *unreviewed])
    )
    print(f"people: {len(unreviewed)} unreviewed")


def main() -> None:
    archive = Archive()
    pins = pinned_pdfs(archive)
    save_rosters(archive, [fetch_roster(cycle, url) for cycle, url in pins.items()])
    hold_new_people(archive)


if __name__ == "__main__":
    main()
