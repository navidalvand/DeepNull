import json
from pathlib import Path

import pytest

from deepnull.cli import main
from deepnull.storage.manifests import DataMode
from deepnull.storage.parquet import verify_dataset


def test_verified_real_features_do_not_substitute_fixture_data(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["features", "build", "--grid", "verified"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED_FOR_1H_VALIDATION"


def test_fixture_quotes_to_causal_labeled_parquet(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pytest.importorskip("polars")
    args = [
        "features",
        "build",
        "--grid",
        "verified",
        "--fixture",
        "--artifact-root",
        str(tmp_path),
        "--code-commit",
        "a" * 40,
    ]
    assert main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "FIXTURE_DATASET_WRITTEN"
    assert receipt["data_mode"] == "FIXTURE" and receipt["publication_mode"] == "COLLECT_ONLY"
    saved = verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=receipt["dataset_id"])
    assert saved.relative_directory == Path(receipt["relative_directory"])
    assert saved.relative_directory.parts[:2] == ("features", "fixture")
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["dataset_id"] == receipt["dataset_id"]
