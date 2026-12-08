"""Value-only job types understood by the exact worker."""

from dataclasses import dataclass


@dataclass(frozen=True)
class StepFeatureJob:
    source: str
    sha256: str
    operation: str
    group: int = 0


@dataclass(frozen=True)
class WorkerMemory:
    regions: bool = True


@dataclass(frozen=True)
class WorkerStopControl:
    milliseconds: int = 140


@dataclass(frozen=True)
class WorkerLateResultControl:
    job: object
    delay_ms: int = 45
