import json
import re
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Self
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    SerializerFunctionWrapHandler,
    WithJsonSchema,
    field_validator,
    model_serializer,
    model_validator,
)

ROOT = Path(__file__).resolve().parent
LCLS = ROOT / "lcls"
PACIFIC = ZoneInfo("America/Los_Angeles")
PDF_ROOT = "https://lcls.slac.stanford.edu/sites/default/files/"
PDF_PATH = r"[0-9]{4}-[0-9]{2}/[A-Za-z0-9_-]+\.pdf"
Name = Annotated[str, Field(pattern=r"\S")]
Cycle = Annotated[str, Field(pattern=r"^run[0-9]+$")]
CalendarName = Literal[
    "TMO-NC",
    "TMO-SC",
    "chemRIXS-NC",
    "chemRIXS-SC",
    "qRIXS-NC",
    "qRIXS-SC",
    "TXI-NC",
    "TXI-SC",
    "XPP",
    "XCS",
    "MFX",
    "CXI",
    "MEC",
]
Proposal = Annotated[
    str, Field(pattern=r"^([0-9]{7}|[LXP][0-9]{5}|[LXPU][0-9]{3}|L[A-Z][0-9]{2})$")
]
# Printed in place of a proposal number, e.g. COMM or PCS.
Activity = Annotated[str, Field(pattern=r"^\S+$")]


def run_number(cycle: Cycle) -> int:
    return int(cycle.removeprefix("run"))


def check_timestamp(value: object) -> object:
    if not isinstance(value, str):
        return value
    # Pydantic also accepts numeric timestamp strings.
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-5][0-9])",
        value,
    ):
        raise ValueError("Expected an RFC 3339 timestamp")
    return datetime.fromisoformat(value.upper())


def normalize_timestamp(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise ValueError("Timestamp outside UTC range") from None


Instant = Annotated[
    AwareDatetime,
    BeforeValidator(check_timestamp),
    AfterValidator(normalize_timestamp),
    PlainSerializer(datetime.isoformat, when_used="json"),
]


def check_version(value: object) -> object:
    # Literal[1] alone accepts JSON true, which equals 1.
    if type(value) is not int:
        raise ValueError("Expected an integer schema version")
    return value


SchemaVersion = Annotated[Literal[1], BeforeValidator(check_version)]
MONTH = r"^[0-9]{4}-(0[1-9]|1[0-2])$"


def parse_month(value: object) -> object:
    if not isinstance(value, str):
        return value
    if not re.fullmatch(MONTH, value):
        raise ValueError("Expected an ISO 8601 month, YYYY-MM")
    return date.fromisoformat(f"{value}-01")


def check_first_day(value: date) -> date:
    if value.day != 1:
        raise ValueError("Expected the first day of a month")
    return value


def month_text(value: date) -> str:
    return f"{value.year:04d}-{value.month:02d}"


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, PACIFIC)


def month_after(month: date) -> date:
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


# JSON says 2026-09; Python holds its first day.
CalendarMonth = Annotated[
    date,
    BeforeValidator(parse_month),
    AfterValidator(check_first_day),
    PlainSerializer(month_text, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": MONTH}),
]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Document(Model):
    schema_version: SchemaVersion
    facility: Literal["lcls"]


def check_bounds(start: datetime | None, end: datetime | None) -> None:
    if start is not None and end is not None and start >= end:
        raise ValueError("end_time must follow start_time")


class CyclePeriod(Model):
    name: Cycle
    start_time: Instant | None = None
    end_time: Instant | None = None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        check_bounds(self.start_time, self.end_time)
        return self


class ScheduleCycles(Model):
    name: Name
    cycles: list[CyclePeriod] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_names(self) -> Self:
        if len({cycle.name for cycle in self.cycles}) != len(self.cycles):
            raise ValueError("Duplicate cycle name")
        return self


class Window(Model):
    start: date
    end_exclusive: date

    @model_validator(mode="after")
    def check_window(self) -> Self:
        if self.start >= self.end_exclusive:
            raise ValueError("end_exclusive must follow start")
        return self

    def __contains__(self, day: date) -> bool:
        return self.start <= day < self.end_exclusive


class PdfSource(Model):
    pdf: str = Field(pattern=rf"^{PDF_PATH}$")

    @property
    def url(self) -> str:
        return PDF_ROOT + self.pdf


class ActiveConfig(PdfSource, Window):
    cycle: Cycle
    calendars: dict[
        CalendarName, Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+$")]
    ] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_sources(self) -> Self:
        if len(set(self.calendars.values())) != len(self.calendars):
            raise ValueError("Duplicate calendar source")
        return self


class CycleEvidence(StrEnum):
    PDF_DATE = "pdf_date"
    PDF_PROPOSAL = "pdf_proposal"
    DATE_ONLY = "date_only"


class QualityFlag(StrEnum):
    ROSTER_DISAGREEMENT = "roster_disagreement"
    GRID_DISAGREEMENT = "grid_disagreement"
    NO_INSTRUMENT_CONFIRMATION = "no_instrument_confirmation"
    # Shares time with another proposal's event in one calendar.
    INTERSECTS = "intersects"
    MULTI_DAY = "multi_day"


# Set by hand; the grid's colors compute grid_disagreement.
InstrumentFlag = Literal[
    QualityFlag.ROSTER_DISAGREEMENT,
    QualityFlag.NO_INSTRUMENT_CONFIRMATION,
]


class HistoryConfig(Window):
    cycles: dict[Cycle, PdfSource] = Field(min_length=1)
    instrument_flags: dict[
        UUID, Annotated[list[InstrumentFlag], Field(min_length=1)]
    ] = Field(default_factory=dict)


class Instrument(StrEnum):
    AMO = "amo"
    SXR = "sxr"
    TMO = "tmo"
    RIX = "rix"
    TXI = "txi"
    XPP = "xpp"
    XCS = "xcs"
    MFX = "mfx"
    CXI = "cxi"
    MEC = "mec"
    UED = "ued"
    # Printed once, in the Run 17 roster.
    SSC = "ssc"


class Endstation(StrEnum):
    CHEMRIXS = "chemrixs"
    QRIXS = "qrixs"


class Station(NamedTuple):
    instrument: Instrument | None
    endstation: Endstation | None = None


def station(text: str) -> Station | None:
    """Reads a printed name: chemRIXS and qRIXS are endstations of RIX."""
    code = text.lower()
    if code in Endstation:
        return Station(Instrument.RIX, Endstation(code))
    # Run 19's legend names the instrument by its technique.
    if code == "rixs":
        return Station(Instrument.RIX)
    if code in Instrument:
        return Station(Instrument(code))
    return None


def check_endstation(place: Station) -> None:
    if place.endstation is not None and place.instrument != Instrument.RIX:
        raise ValueError("Endstations belong to RIX")


def instrument(calendar: CalendarName, start: datetime) -> Instrument:
    if start.astimezone(PACIFIC).year <= 2018:
        if calendar == "TMO-NC":
            return Instrument.AMO
        if calendar == "TXI-NC":
            return Instrument.SXR
    name = calendar.split("-")[0].lower()
    return Instrument.RIX if name.endswith("rixs") else Instrument(name)


class CalendarEvent(Model):
    id: UUID
    calendar: CalendarName
    instrument: Instrument
    proposal_id: Proposal | None
    start: Instant
    end: Instant
    last_modified: Instant

    @field_validator("id")
    @classmethod
    def check_id(cls, value: UUID) -> UUID:
        if value.version != 5:
            raise ValueError("Expected a UUIDv5 event ID")
        return value

    @property
    def label(self) -> str:
        return f"{self.calendar} {self.start.isoformat()}"

    @property
    def local_start(self) -> datetime:
        return self.start.astimezone(PACIFIC)

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if self.instrument != instrument(self.calendar, self.start):
            raise ValueError(f"{self.label}: instrument disagrees with calendar")
        if self.end <= self.start:
            raise ValueError(f"{self.label}: end must follow start")
        return self


class ScheduleEvent(CalendarEvent):
    cycle_evidence: CycleEvidence
    quality_flags: list[QualityFlag] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        if self.proposal_id is None and self.cycle_evidence != CycleEvidence.DATE_ONLY:
            raise ValueError(f"{self.label}: cycle_evidence requires proposal_id")
        return self


class ScheduleSource(Model):
    schedule: str = Field(pattern=rf"^{re.escape(PDF_ROOT)}{PDF_PATH}$")

    @property
    def pdf(self) -> str:
        return self.schedule.removeprefix(PDF_ROOT)


class Schedule(Document):
    cycle: Cycle
    # Null until the grid, roster and calendars agree on a shift.
    start_time: Instant | None
    end_time: Instant | None
    source: ScheduleSource
    events: list[ScheduleEvent] = Field(min_length=1)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        check_bounds(self.start_time, self.end_time)
        return self

    @model_validator(mode="after")
    def unique_ids(self) -> Self:
        ids = set()
        for event in self.events:
            if event.id in ids:
                raise ValueError(f"{event.label}: duplicate event id")
            ids.add(event.id)
        return self


class Shift(StrEnum):
    DAY = "day"
    NIGHT = "night"


class Beam(StrEnum):
    LCLS_NC = "lcls-nc"
    LCLS_SC = "lcls-sc"
    MEV_UED = "mev-ued"


class GridSlot(Model):
    beam: Beam
    shift: Shift
    # Read from the bar's color; None when the legend lacks it.
    instrument: Instrument | None
    endstation: Endstation | None
    proposal_id: Proposal | None
    activity: Activity | None
    first_day: date
    last_day: date

    @model_validator(mode="after")
    def check_slot(self) -> Self:
        if self.last_day < self.first_day:
            raise ValueError("last_day must not precede first_day")
        if self.proposal_id and self.activity:
            raise ValueError("Expected a proposal or an activity, not both")
        check_endstation(Station(self.instrument, self.endstation))
        return self


class Grid(Document):
    cycle: Cycle
    source: ScheduleSource
    # Months the grid prints; Run 21 skips six.
    months: list[CalendarMonth] = Field(min_length=1)
    slots: list[GridSlot] = Field(min_length=1)

    @property
    def window(self) -> Window:
        return Window(start=self.months[0], end_exclusive=month_after(self.months[-1]))

    def prints(self, day: date) -> bool:
        return day.replace(day=1) in self.months


class Person(Model):
    name: Name
    given_name: str | None
    family_name: Name


class Category(StrEnum):
    GENERAL_USER = "General User"
    CAMPAIGN = "Campaign"
    SUPER_CAMPAIGN = "Super-Campaign"
    IN_HOUSE = "In-House"
    IH_COMM = "IH-COMM"
    DATA_COLLECTION_AND_SCREENING = "DC&S"
    RAPID_ACCESS = "Rapid Access"
    EARLY_SCIENCE = "Early Science"
    DIRECTORS_DISCRETION = "Director's Discretion"


class RosterEntry(Model):
    proposal_id: Proposal | None
    activity: Activity | None
    instrument: Instrument | None
    endstation: Endstation | None
    spokesperson: Person | None
    title: str
    # Null when the cell is blank; left out when the roster lacks the column.
    point_of_contact: Person | None = None
    category: Category | None = None

    @model_validator(mode="after")
    def one_identifier(self) -> Self:
        if (self.proposal_id is None) == (self.activity is None):
            raise ValueError("Expected a proposal_id or an activity")
        check_endstation(Station(self.instrument, self.endstation))
        return self

    @model_serializer(mode="wrap")
    def omit_missing_columns(
        self, serialize: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        fields = serialize(self)
        return {
            name: value
            for name, value in fields.items()
            if name in self.model_fields_set
        }


class Roster(Document):
    cycle: Cycle
    source: ScheduleSource
    columns: list[str] = Field(min_length=4)
    entries: list[RosterEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def same_columns(self) -> Self:
        first = self.entries[0].model_fields_set
        if any(entry.model_fields_set != first for entry in self.entries):
            raise ValueError("Expected the same columns in every entry")
        return self


def check_orcid(value: str) -> str:
    # ISO 7064 MOD 11-2, as ORCID specifies.
    total = 0
    for digit in value.replace("-", "")[:-1]:
        total = (total + int(digit)) * 2
    check = (12 - total % 11) % 11
    if value[-1] != ("X" if check == 10 else str(check)):
        raise ValueError("Bad ORCID check digit")
    return value


Orcid = Annotated[
    str,
    Field(pattern=r"^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]$"),
    AfterValidator(check_orcid),
]


class IdentityMatch(StrEnum):
    CONFIRMED = "confirmed"
    UNSURE = "unsure"
    NOT_FOUND = "not_found"
    # Printed in a roster, not yet looked up.
    UNREVIEWED = "unreviewed"


class Identity(Model):
    # ORCID's name when confirmed, else the roster's split.
    given_name: Name | None
    family_name: Name
    match: IdentityMatch
    orcid: Orcid | None
    google_scholar: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{12}$")] | None
    # Exact roster spellings, to join roster rows.
    roster_names: list[Name] = Field(min_length=1)

    @model_validator(mode="after")
    def ids_only_when_confirmed(self) -> Self:
        confirmed = self.match == IdentityMatch.CONFIRMED
        if confirmed != (self.orcid is not None):
            raise ValueError("Exactly the confirmed people have an ORCID")
        if self.google_scholar is not None and not confirmed:
            raise ValueError("Only confirmed people have a Google Scholar ID")
        return self


class People(Document):
    people: list[Identity] = Field(min_length=1)

    @model_validator(mode="after")
    def one_person_each(self) -> Self:
        names = [name for person in self.people for name in person.roster_names]
        orcids = [person.orcid for person in self.people if person.orcid]
        if len(set(names)) != len(names) or len(set(orcids)) != len(orcids):
            raise ValueError("A roster name or ORCID belongs to one person")
        return self


def schema(model: type[Model]) -> dict[str, object]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        **model.model_json_schema(),
    }


SCHEMAS: dict[str, type[Model]] = {
    "schedule.json": Schedule,
    "cycles.json": ScheduleCycles,
    "roster.json": Roster,
    "grid.json": Grid,
    "people.json": People,
}


if __name__ == "__main__":
    for filename, model in SCHEMAS.items():
        (ROOT / "schemas" / filename).write_text(
            json.dumps(schema(model), indent=2) + "\n"
        )
