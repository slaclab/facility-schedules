from dataclasses import dataclass
from pathlib import Path

from models import (
    LCLS,
    ActiveConfig,
    Cycle,
    Grid,
    HistoryConfig,
    Model,
    People,
    Roster,
    Schedule,
    ScheduleCycles,
    run_number,
)


@dataclass(frozen=True)
class File[M: Model]:
    path: Path
    model: type[M]

    def read(self) -> M:
        return self.model.model_validate_json(self.path.read_bytes())

    def save(self, document: M) -> None:
        self.path.parent.mkdir(exist_ok=True)
        # A crash mid-write leaves the old file whole.
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(document.model_dump_json(indent=2) + "\n")
        temporary.replace(self.path)


@dataclass(frozen=True)
class RunFiles[M: (Schedule, Grid, Roster)]:
    """One file per run: run26.json, run27.json."""

    directory: Path
    model: type[M]

    def path(self, cycle: Cycle) -> Path:
        return self.directory / f"{cycle}.json"

    def cycles(self) -> list[Cycle]:
        names = [path.stem for path in self.directory.glob("run*.json")]
        return sorted(names, key=run_number)

    def read(self, cycle: Cycle) -> M:
        document = File(self.path(cycle), self.model).read()
        if document.cycle != cycle:
            raise ValueError(f"{cycle}.json: unexpected cycle {document.cycle}")
        return document

    def find(self, cycle: Cycle) -> M | None:
        return self.read(cycle) if self.path(cycle).exists() else None

    def all(self) -> list[M]:
        """Every run's document, oldest first."""
        return [self.read(cycle) for cycle in self.cycles()]

    def save(self, document: M) -> None:
        File(self.path(document.cycle), self.model).save(document)


class Archive:
    """The committed files of one facility.

    lcls/
      active.json  history.json  people.json
      xray/cycles.json
      run27.json           schedules
      grids/run27.json     grids
      rosters/run27.json   rosters
    """

    def __init__(self, directory: Path = LCLS) -> None:
        self.active = File(directory / "active.json", ActiveConfig)
        self.history = File(directory / "history.json", HistoryConfig)
        self.people = File(directory / "people.json", People)
        self.xray_cycles = File(directory / "xray/cycles.json", ScheduleCycles)
        self.schedules = RunFiles(directory, Schedule)
        self.grids = RunFiles(directory / "grids", Grid)
        self.rosters = RunFiles(directory / "rosters", Roster)
