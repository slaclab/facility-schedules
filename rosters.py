import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from enum import Enum, auto
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType

import pymupdf

from models import (
    LCLS,
    PDF_ROOT,
    AnyRosterEntry,
    BaseRosterEntry,
    CategorizedRosterEntry,
    Category,
    ContactRosterEntry,
    Endstation,
    GridSource,
    Identity,
    IdentityMatch,
    Instrument,
    People,
    Person,
    Roster,
    RosterEntry,
    ScheduleSource,
)
from sources import download, pinned_pdfs, proposal_number, save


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


def parse_instrument(text: str) -> tuple[Instrument | None, Endstation | None]:
    if not text:
        return None, None
    # Rosters print ChemRIXS, chemRIXS and qRIXS, all on RIX.
    code = text.lower()
    if code in Endstation:
        return Instrument.RIX, Endstation(code)
    return Instrument(code), None


def entry(cells: dict[Column, str]) -> AnyRosterEntry:
    number = cells[Column.NUMBER]
    proposal_id = proposal_number(number)
    instrument, endstation = parse_instrument(cells[Column.INSTRUMENT])
    base = BaseRosterEntry(
        proposal_id=proposal_id,
        activity=None if proposal_id else number,
        instrument=instrument,
        endstation=endstation,
        spokesperson=person(cells[Column.SPOKESPERSON]),
        title=cells[Column.TITLE],
    )
    if Column.CATEGORY in cells:
        category = cells[Column.CATEGORY]
        return CategorizedRosterEntry(
            **dict(base),
            point_of_contact=contact(cells[Column.POINT_OF_CONTACT]),
            category=Category(category) if category else None,
        )
    if Column.POINT_OF_CONTACT in cells:
        return ContactRosterEntry(
            **dict(base), point_of_contact=contact(cells[Column.POINT_OF_CONTACT])
        )
    return RosterEntry(**dict(base))


def column_edges(page: pymupdf.Page) -> list[float]:
    bands: list[list[float]] = []
    for x0, _, x1, *_ in sorted(page.get_text("words")):
        if bands and x0 <= bands[-1][1] + GAP:
            bands[-1][1] = max(bands[-1][1], x1)
        else:
            bands.append([x0, x1])
    inner = [(left[1] + right[0]) / 2 for left, right in pairwise(bands)]
    return [bands[0][0] - 1, *inner, bands[-1][1] + 1]


def page_rows(page: pymupdf.Page) -> list[list[str]]:
    tables = page.find_tables().tables
    if not tables:
        # Runs 13–17 rule rows but not columns.
        tables = page.find_tables(
            vertical_strategy="explicit",
            vertical_lines=column_edges(page),
            horizontal_strategy="lines",
        ).tables
    return [[clean(c) for c in row] for t in tables for row in t.extract()]


def parse_roster(data: bytes) -> tuple[list[str], list[AnyRosterEntry]]:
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


def fetch_roster(cycle: str, source: GridSource) -> Roster:
    url = PDF_ROOT + source.pdf
    header, entries = parse_roster(download(url, cycle, "application/pdf"))
    return Roster(
        schema_version=1,
        facility="lcls",
        cycle=cycle,
        source=ScheduleSource(schedule=url),
        columns=header,
        entries=entries,
    )


def save_rosters(directory: Path, fetched: list[Roster]) -> None:
    rosters = {
        path.stem: Roster.model_validate_json(path.read_bytes())
        for path in directory.glob("run*.json")
    } | {roster.cycle: roster for roster in fetched}
    # A new run's splits fix earlier rosters.
    splits = printed_splits(
        row.spokesperson
        for roster in rosters.values()
        for row in roster.entries
        if row.spokesperson
    )
    for roster in rosters.values():
        save(directory / f"{roster.cycle}.json", resplit(roster, splits))
        print(f"{roster.cycle}: {len(roster.entries)} entries")


def hold_new_people(directory: Path) -> None:
    """Rebuilds the unreviewed entries from the names no reviewed person has.

    Set `match` when editing one, or the next refresh rewrites it.
    """
    path = directory / "people.json"
    people = People.model_validate_json(path.read_bytes())
    reviewed = [p for p in people.people if p.match != IdentityMatch.UNREVIEWED]
    known = {name for someone in reviewed for name in someone.roster_names}
    printed: dict[str, Person] = {}
    for roster in sorted((directory / "rosters").glob("run*.json")):
        for row in Roster.model_validate_json(roster.read_bytes()).entries:
            # The spokesperson column splits a full name; the contact one doesn't.
            for someone in (getattr(row, "point_of_contact", None), row.spokesperson):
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
    save(path, People(**dict(people) | {"people": [*reviewed, *unreviewed]}))
    print(f"people: {len(unreviewed)} unreviewed")


def main() -> None:
    sources = pinned_pdfs(LCLS)
    directory = LCLS / "rosters"
    directory.mkdir(exist_ok=True)
    save_rosters(
        directory, [fetch_roster(cycle, source) for cycle, source in sources.items()]
    )
    hold_new_people(LCLS)


if __name__ == "__main__":
    main()
