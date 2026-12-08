from datetime import UTC, datetime, timedelta, timezone

import pytest

from deepnull.training.splits import Origin, Split, chronological_split

START = datetime(2026, 1, 1, tzinfo=UTC)


def at(hours: int) -> datetime:
    return START + timedelta(hours=hours)


def origins() -> tuple[Origin, ...]:
    return tuple(Origin(at(i), at(i + 1)) for i in range(48))


def split(rows: tuple[Origin, ...]) -> Split:
    return chronological_split(
        rows,
        calibration_start=at(30),
        holdout_start=at(40),
        validation_starts=(at(10), at(20)),
    )


def test_partitions_are_disjoint_and_purged() -> None:
    result = split(origins())
    assert result.development == tuple(range(29))
    assert result.calibration == tuple(range(30, 39))
    assert result.holdout == tuple(range(40, 48))
    assert result.purged == (29, 39)
    assert result.folds[0].train == tuple(range(9))
    assert result.folds[0].validation == tuple(range(10, 19))
    assert result.folds[1].train == tuple(range(19))
    assert result.folds[1].validation == tuple(range(20, 29))


def test_all_fold_labels_mature_strictly_before_next_partition() -> None:
    rows = origins()
    result = split(rows)
    for fold in result.folds:
        assert max(rows[i].target_at for i in fold.train) + timedelta(minutes=5) < min(
            rows[i].as_of for i in fold.validation
        )
    assert max(rows[i].target_at for i in result.calibration) + timedelta(minutes=5) < at(40)


def test_exact_boundary_is_purged_even_with_zero_tolerance() -> None:
    result = chronological_split(
        origins(),
        calibration_start=at(30),
        holdout_start=at(40),
        validation_starts=(at(10),),
        tolerance=timedelta(0),
    )
    assert result.purged == (29, 39)


def test_future_append_does_not_change_earlier_partitions() -> None:
    rows = origins()
    earlier = split(rows)
    later = split((*rows, Origin(at(48), at(49))))
    assert earlier.development == later.development
    assert earlier.calibration == later.calibration
    assert earlier.folds == later.folds


@pytest.mark.parametrize(
    "rows",
    [
        (),
        (Origin(at(1), at(2)),),
        (Origin(at(2), at(3)), Origin(at(1), at(2))),
        (Origin(at(1), at(2)), Origin(at(1), at(2))),
    ],
)
def test_invalid_origin_sequences_fail_closed(rows: tuple[Origin, ...]) -> None:
    with pytest.raises(ValueError):
        split(rows)


def test_invalid_boundaries_and_tolerance() -> None:
    for starts, tolerance in [
        ((at(20), at(10)), timedelta(0)),
        ((at(10),), timedelta(minutes=6)),
        ((), timedelta(0)),
        ((at(10).replace(tzinfo=None),), timedelta(0)),
    ]:
        with pytest.raises(ValueError):
            chronological_split(
                origins(),
                calibration_start=at(30),
                holdout_start=at(40),
                validation_starts=starts,
                tolerance=tolerance,
            )


def test_elapsed_horizon_and_timezone_normalization() -> None:
    with pytest.raises(ValueError):
        Origin(at(0), at(2))
    with pytest.raises(ValueError):
        Origin(at(0).replace(tzinfo=None), at(1))
    local = timezone(timedelta(hours=3, minutes=30))
    assert Origin(at(0).astimezone(local), at(1)) == Origin(at(0), at(1))
