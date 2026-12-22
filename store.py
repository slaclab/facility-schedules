from dataclasses import dataclass
from pathlib import Path

from models import (
    LCLS,
    Cycle,
    HistoryConfig,
    Model,
    People,
    Run,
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
class RunFiles:
    """One file per run: run26.json, run27.json."""

    directory: Path

    def path(self, cycle: Cycle) -> Path:
        return self.directory / f"{cycle}.json"

    def cycles(self) -> list[Cycle]:
        names = [path.stem for path in self.directory.glob("run*.json")]
        return sorted(names, key=run_number)

    def read(self, cycle: Cycle) -> Run:
        run = File(self.path(cycle), Run).read()
        if run.cycle != cycle:
            raise ValueError(f"{cycle}.json: unexpected cycle {run.cycle}")
        return run

    def find(self, cycle: Cycle) -> Run | None:
        return self.read(cycle) if self.path(cycle).exists() else None

    def all(self) -> list[Run]:
        """Every run, oldest first."""
        return [self.read(cycle) for cycle in self.cycles()]

    def save(self, run: Run) -> None:
        File(self.path(run.cycle), Run).save(run)


class Archive:
    """The committed files of one facility.

    X-ray and MeV-UED number their runs separately:

    lcls/
      history.json  people.json
      xray/cycles.json  xray/run27.json
      mev-ued/cycles.json
    """

    def __init__(self, directory: Path = LCLS) -> None:
        self.history = File(directory / "history.json", HistoryConfig)
        self.people = File(directory / "people.json", People)
        self.runs = RunFiles(directory / "xray")
        self.xray_cycles = File(directory / "xray/cycles.json", ScheduleCycles)
        self.ued_cycles = File(directory / "mev-ued/cycles.json", ScheduleCycles)
