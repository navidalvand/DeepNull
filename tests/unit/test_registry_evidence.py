"""Synthetic offline evidence files; never production artifacts or held outcomes."""

import hashlib
import os
from pathlib import Path

import pytest

from deepnull.operations.registry_rehydrate import _MAX_SUMMARY_BYTES
from deepnull.operations.signed_receipts import _MAX_BYTES
from deepnull.storage.registry_evidence import (
    RegistryEvidenceRefused,
    RegistryEvidenceRole,
    read_registry_evidence,
)

_RECEIPT = b'{"synthetic":"not an authorized receipt"}'
_SUMMARY = b'{"synthetic":"not a real performance report"}'


def _hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _root(parent: Path, name: str = "objects") -> Path:
    root = parent / name
    root.mkdir(mode=0o700)
    for role in RegistryEvidenceRole:
        (root / role.value).mkdir(mode=0o700)
    return root


def _put(
    root: Path,
    data: bytes = _RECEIPT,
    *,
    role: RegistryEvidenceRole = RegistryEvidenceRole.RECEIPT,
    name: str | None = None,
) -> Path:
    path = root / role.value / (name if name is not None else _hash(data))
    path.write_bytes(data)
    path.chmod(0o400)
    return path


def _read(root: Path, digest: str = _hash(_RECEIPT)) -> bytes:
    return read_registry_evidence(root, role=RegistryEvidenceRole.RECEIPT, expected_sha256=digest)


def test_exact_receipt_and_summary_private_no_implicit_writes(tmp_path: Path) -> None:
    root = _root(tmp_path)
    receipt = _put(root)
    summary = _put(root, _SUMMARY, role=RegistryEvidenceRole.EVALUATION_SUMMARY)
    root.chmod(0o500)
    (root / "receipts").chmod(0o500)
    before = {name.relative_to(root) for name in root.rglob("*")}
    try:
        assert _read(root) == _RECEIPT
        assert (
            read_registry_evidence(
                root, role=RegistryEvidenceRole.EVALUATION_SUMMARY, expected_sha256=summary.name
            )
            == _SUMMARY
        )
        assert {name.relative_to(root) for name in root.rglob("*")} == before
        assert receipt.stat().st_mode & 0o777 == 0o400
    finally:
        (root / "receipts").chmod(0o700)
        root.chmod(0o700)


def test_no_cross_role_fallback_or_store_creation(tmp_path: Path) -> None:
    missing = tmp_path / "not-present"
    with pytest.raises(RegistryEvidenceRefused, match="missing or unsafe"):
        _read(missing)
    assert not missing.exists()
    root = _root(tmp_path)
    summary = _put(root, _SUMMARY, role=RegistryEvidenceRole.EVALUATION_SUMMARY)
    with pytest.raises(RegistryEvidenceRefused, match="missing or unsafe"):
        _read(root, summary.name)
    assert not (root / "receipts" / summary.name).exists()


@pytest.mark.parametrize(
    "digest",
    ["A" * 64, "a" * 63, "a" * 65, ".", "../evidence", "/etc/passwd", "0" * 64 + "\n"],
)
def test_object_name_is_an_exact_lowercase_sha256(tmp_path: Path, digest: str) -> None:
    with pytest.raises(RegistryEvidenceRefused, match="lowercase digest"):
        _read(_root(tmp_path), digest)


@pytest.mark.parametrize(
    "root", [Path("objects"), Path("/"), Path("//other/objects"), Path("/tmp/../objects")]
)
def test_store_root_must_be_explicit_absolute_without_parent_motion(root: Path) -> None:
    with pytest.raises(RegistryEvidenceRefused, match="explicit private root"):
        _read(root)


def test_string_role_not_interpreted_as_directory_name(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(RegistryEvidenceRefused, match="explicit private root"):
        read_registry_evidence(root, role="receipts", expected_sha256=_hash(_RECEIPT))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("role", "cap"),
    [
        (RegistryEvidenceRole.RECEIPT, _MAX_BYTES),
        (RegistryEvidenceRole.EVALUATION_SUMMARY, _MAX_SUMMARY_BYTES),
    ],
)
def test_exact_consumer_caps_accept_bound_and_refuse_excess(
    tmp_path: Path, role: RegistryEvidenceRole, cap: int
) -> None:
    root = _root(tmp_path)
    accepted = b"s" * cap
    ok = _put(root, accepted, role=role)
    assert read_registry_evidence(root, role=role, expected_sha256=ok.name) == accepted
    refuse = _put(root, b"s" * (cap + 1), role=role)
    with pytest.raises(RegistryEvidenceRefused, match="bounded private regular object"):
        read_registry_evidence(root, role=role, expected_sha256=refuse.name)


@pytest.mark.parametrize("target", ["ancestor", "root", "bucket", "object"])
def test_no_symlink_component_even_if_target_is_exact(tmp_path: Path, target: str) -> None:
    actual_parent = tmp_path / "original"
    actual_parent.mkdir(mode=0o700)
    actual = _root(actual_parent)
    original_object = _put(actual)
    root = actual
    if target == "ancestor":
        aliased_parent = tmp_path / "aliased"
        aliased_parent.symlink_to(actual_parent, target_is_directory=True)
        root = aliased_parent / "objects"
    elif target == "root":
        root = tmp_path / "alias"
        root.symlink_to(actual, target_is_directory=True)
    elif target == "bucket":
        original_object.parent.rename(tmp_path / "old-bucket")
        original_object.parent.symlink_to(tmp_path / "old-bucket", target_is_directory=True)
    else:
        original_object.rename(tmp_path / "original-object")
        original_object.symlink_to(tmp_path / "original-object")
    with pytest.raises(RegistryEvidenceRefused):
        _read(root)


@pytest.mark.parametrize(
    ("target", "mode"), [("ancestor", 0o777), ("root", 0o750), ("bucket", 0o755)]
)
def test_no_other_principal_can_write_parent_or_enter_private_directory(
    tmp_path: Path, target: str, mode: int
) -> None:
    parent = tmp_path / "lineage"
    parent.mkdir(mode=0o700)
    root = _root(parent)
    _put(root)
    paths = {"ancestor": parent, "root": root, "bucket": root / "receipts"}
    paths[target].chmod(mode)
    with pytest.raises(
        RegistryEvidenceRefused, match=r"(parent permits|private and owner-controlled)"
    ):
        _read(root)


@pytest.mark.parametrize(
    "unsafe", ["directory", "fifo", "hardlink", "group-readable", "writable", "empty"]
)
def test_special_nonprivate_and_unsealed_objects_fail_without_blocking(
    tmp_path: Path, unsafe: str
) -> None:
    root = _root(tmp_path)
    name = _hash(_RECEIPT) if unsafe != "empty" else _hash(b"")
    path = root / "receipts" / name
    match unsafe:
        case "directory":
            path.mkdir(mode=0o400)
        case "fifo":
            os.mkfifo(path, mode=0o400)
        case "hardlink":
            target = _put(root)
            (tmp_path / "outside-link").hardlink_to(target)
        case "empty":
            _put(root, b"")
        case "group-readable":
            _put(root).chmod(0o440)
        case "writable":
            _put(root).chmod(0o600)
    with pytest.raises(RegistryEvidenceRefused, match="bounded private regular object"):
        _read(root, name)


def test_stable_wrong_content_is_refused_and_diagnostics_are_redacted(tmp_path: Path) -> None:
    root = _root(tmp_path)
    wrong = _put(root, b"untrusted content not correct", name=_hash(_RECEIPT))
    with pytest.raises(RegistryEvidenceRefused, match="checksum disagrees") as error:
        _read(root)
    assert str(wrong) not in str(error.value)
    assert wrong.name not in str(error.value)
    assert "untrusted content" not in str(error.value)


def test_root_walk_uses_held_parent_before_directory_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    _put(root, b"wrong original object", name=_hash(_RECEIPT))
    alternate = _root(tmp_path, "replacement")
    _put(alternate)
    original_open = os.open
    swapped = False

    def swap(path: str | bytes, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        nonlocal swapped
        if path == "receipts" and not swapped:
            swapped = True
            root.rename(tmp_path / "old-original")
            alternate.rename(root)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(RegistryEvidenceRefused, match="checksum disagrees"):
        _read(root)
    assert swapped
    assert _read(root) == _RECEIPT  # only a new verified traversal sees the replacement


def test_replacement_at_object_open_does_not_replace_committed_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    target = _put(root)
    original_open = os.open

    def swap(path: str | bytes, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == target.name:
            target.rename(tmp_path / "moved")
            _put(root)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(RegistryEvidenceRefused, match="changed before reading"):
        _read(root)


@pytest.mark.parametrize("mutation", ["truncate", "larger", "same-size", "rename-with-replacement"])
def test_during_read_truncation_growth_mutation_and_final_relink_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    root = _root(tmp_path)
    target = _put(root)
    original_read = os.read
    mutated = False
    requested: list[int] = []

    def during(fd: int, n: int) -> bytes:
        nonlocal mutated
        requested.append(n)
        data = original_read(fd, n)
        if not mutated:
            mutated = True
            if mutation == "rename-with-replacement":
                target.rename(tmp_path / "moved")
                _put(root)
            else:
                target.chmod(0o600)
                match mutation:
                    case "truncate":
                        target.write_bytes(b"cut")
                    case "larger":
                        target.write_bytes(_RECEIPT + b"y" * (_MAX_BYTES * 4))
                    case "same-size":
                        target.write_bytes(b"z" * len(_RECEIPT))
                target.chmod(0o400)
        return data

    monkeypatch.setattr(os, "read", during)
    with pytest.raises(
        RegistryEvidenceRefused, match=r"(changed while reading|bounded private object)"
    ):
        _read(root)
    assert mutated
    assert max(requested) <= len(_RECEIPT) + 1 and sum(requested) <= len(_RECEIPT) + 2
