"""Pure chronological split construction, independent of model and storage adapters."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True, slots=True)
class Origin:
    as_of: datetime
    target_at: datetime

    def __post_init__(self) -> None:
        for name in ("as_of", "target_at"):
            value = getattr(self, name)
            if value.utcoffset() is None:
                raise ValueError("timezone-aware origin and target required")
            object.__setattr__(self, name, value.astimezone(UTC))
        if self.target_at - self.as_of != timedelta(hours=1):
            raise ValueError("target must be exactly 60 elapsed minutes after origin")


@dataclass(frozen=True, slots=True)
class Fold:
    train: tuple[int, ...]
    validation: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Split:
    development: tuple[int, ...]
    calibration: tuple[int, ...]
    holdout: tuple[int, ...]
    purged: tuple[int, ...]
    folds: tuple[Fold, ...]


def chronological_split(
    origins: tuple[Origin, ...],
    *,
    calibration_start: datetime,
    holdout_start: datetime,
    validation_starts: tuple[datetime, ...],
    tolerance: timedelta = timedelta(minutes=5),
) -> Split:
    """Use explicit preregistered boundaries; purge labels and embargo prior origins.

    Return original row indices, never inspecting labels or values. The last
    development fold ends at calibration_start. The conservative embargo is
    the horizon plus matching tolerance; boundary equality is excluded.
    """
    if not timedelta(0) <= tolerance <= timedelta(minutes=5):
        raise ValueError("matching tolerance must be between zero and five minutes")
    boundaries = (*validation_starts, calibration_start, holdout_start)
    if not validation_starts or any(x.utcoffset() is None for x in boundaries):
        raise ValueError("explicit aware validation, calibration and holdout boundaries required")
    times = tuple(x.astimezone(UTC) for x in boundaries)
    if any(a >= b for a, b in zip(times, times[1:], strict=False)):
        raise ValueError("boundaries must be strictly increasing")
    if not origins or any(a.as_of >= b.as_of for a, b in zip(origins, origins[1:], strict=False)):
        raise ValueError("origins must be nonempty, unique and chronological")
    cal, hold = times[-2:]
    embargo = timedelta(hours=1) + tolerance

    def before(row: Origin, boundary: datetime) -> bool:
        return row.target_at + tolerance < boundary and row.as_of + embargo < boundary

    development = tuple(i for i, row in enumerate(origins) if before(row, cal))
    calibration = tuple(
        i for i, row in enumerate(origins) if cal <= row.as_of and before(row, hold)
    )
    holdout = tuple(i for i, row in enumerate(origins) if row.as_of >= hold)
    if not development or not calibration or not holdout:
        raise ValueError("insufficient eligible origins for all three partitions")
    folds = []
    for start, end in zip(times[:-2], times[1:-1], strict=True):
        train = tuple(i for i in development if before(origins[i], start))
        validation = tuple(
            i for i in development if start <= origins[i].as_of and before(origins[i], end)
        )
        if not train or not validation:
            raise ValueError("empty walk-forward train or validation partition")
        folds.append(Fold(train, validation))
    used = set(development) | set(calibration) | set(holdout)
    purged = tuple(i for i in range(len(origins)) if i not in used)
    return Split(development, calibration, holdout, purged, tuple(folds))
