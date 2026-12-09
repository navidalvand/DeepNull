"""Offline exact-commit packaging checks against local synthetic Git repositories."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
from collections.abc import Callable
from pathlib import Path

import pytest

from tools import release_source_manifest as package

_SECRET = b"private-synthetic-owner-packaging-secret"


def _git(repo: Path, *args: str) -> str:
    env = {
        "LC_ALL": "C",
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture QA",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture QA",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_AUTHOR_DATE": "2025-01-03T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2025-01-03T00:00:00+00:00",
    }
    return subprocess.check_output(
        ["/usr/bin/git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        env=env,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=5,
    ).strip()


def _put(repo: Path, name: str, data: bytes) -> None:
    f = repo / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)


def _repo(root: Path) -> tuple[Path, str]:
    root.mkdir(mode=0o700)
    _git(root, "init", "--template=", "--object-format=sha1")
    for path in package._REQUIRED:
        _put(root, path, b"tracked synthetic reference only\n")
    _put(
        root,
        package._FIXTURE_LAUNCHER,
        b"#!/bin/sh\n# Synthetic fixture launcher placeholder.\nexit 0\n",
    )
    _put(root, "migrations/versions/p01_0001.py", b"revision = 'p01_0001'\ndown_revision = None\n")
    _put(
        root,
        "migrations/versions/p09_0002.py",
        b"revision = 'p09_0002'\ndown_revision = 'p01_0001'\n",
    )
    _put(root, package._SCHEMA_SOURCE, b'SCHEMA_REVISION: Final = "p09_0002"\n')
    openapi = {
        "openapi": "3.1.0",
        "info": {"version": "1.0.0"},
        "paths": {route: {"get": {}} for route in sorted(package._ROUTES)},
    }
    _put(root, package._OPENAPI, json.dumps(openapi).encode())
    _git(root, "add", "--", ".")
    _git(root, "commit", "-m", "Synthetic packaging inputs")
    sha = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "--detach", sha)
    return root, sha


def _outdir(tmp_path: Path, folder: str) -> Path:
    output = tmp_path / folder
    output.mkdir(mode=0o700)
    return output


@pytest.fixture
def candidate(tmp_path: Path) -> tuple[Path, str, Path, Path, str]:
    repo, commit = _repo(tmp_path / "repo")
    output = _outdir(tmp_path, "candidate")
    digest = package.generate(repo, commit, output)
    return repo, commit, output / package._ARCHIVE, output / package._MANIFEST, digest


def _replace_tar(
    archive: Path,
    destination: Path,
    sha: str,
    transform: Callable[[tarfile.TarInfo, bytes], list[tuple[tarfile.TarInfo, bytes]]],
) -> None:
    with archive.open("rb") as source, destination.open("wb") as destination_stream:
        git_header = source.read(1024)
        assert sha.encode() in git_header
        destination_stream.write(git_header)
        source.seek(0)
        with (
            tarfile.open(fileobj=source, mode="r:") as original,
            tarfile.open(
                fileobj=destination_stream, mode="w:", format=tarfile.USTAR_FORMAT
            ) as target,
        ):
            for member in original:
                stream = original.extractfile(member) if member.isfile() else None
                data = stream.read() if stream is not None else b""
                member.pax_headers = {}
                for changed, body in transform(member, data):
                    changed.size = len(body)
                    target.addfile(changed, io.BytesIO(body) if changed.isfile() else None)


def test_exact_byte_determinism_independent_verify_and_no_worktree_secrets(
    candidate: tuple[Path, str, Path, Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, archive, manifest, digest = candidate
    _put(repo, ".env.example", _SECRET)
    _put(repo, ".env", _SECRET)
    _put(repo, "artifacts/fixture-evaluation/report.json", _SECRET)
    _put(repo, ".gitattributes", b"README.md export-ignore\n")
    _put(repo, ".git/info/attributes", b"Makefile export-ignore\n")
    attrs = repo / "private-external-attrs"
    attrs.write_bytes(b"README.md export-ignore\n")
    _git(repo, "config", "core.attributesFile", str(attrs))
    monkeypatch.setenv("GIT_DIR", str(repo / "wrong"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "tar.umask")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "0777")
    output = _outdir(tmp_path, "repeated")
    assert package.generate(repo, sha, output) == digest
    assert (output / package._ARCHIVE).read_bytes() == archive.read_bytes()
    assert (output / package._MANIFEST).read_bytes() == manifest.read_bytes()
    assert all(
        f.stat().st_mode & 0o777 == 0o600 and f.stat().st_nlink == 1 for f in (archive, manifest)
    )
    assert _SECRET not in archive.read_bytes() + manifest.read_bytes()
    document = json.loads(manifest.read_bytes())
    assert document["source_commit"] == sha
    assert document["scope"] == "PRIVATE_FIXTURE_COLLECT_ONLY"
    assert (
        document["authority"]
        == "SOURCE_BYTES_ONLY_NOT_SIGNED_NOT_CI_APPROVAL_NOT_DEPLOYMENT_PERMISSION"
    )
    assert document["archive"]["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert document["migration"]["head"] == "p09_0002"
    assert document["openapi"]["version"] == "1.0.0"
    assert (
        document["required_file_sha256"][package._FIXTURE_LAUNCHER]
        == hashlib.sha256((repo / package._FIXTURE_LAUNCHER).read_bytes()).hexdigest()
    )

    def no_git(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("the independent verifier must not use a checkout or invoke Git")

    monkeypatch.setattr(package, "_git", no_git)
    package.verify(archive, manifest, sha, digest)


@pytest.mark.parametrize("value", ["HEAD", "f" * 40, "A" * 40])
def test_generate_refuses_nonexact_checkout(tmp_path: Path, value: str) -> None:
    repo, _ = _repo(tmp_path / "repo")
    output = _outdir(tmp_path, "out")
    with pytest.raises(package.Refused):
        package.generate(repo, value, output)
    assert not list(output.iterdir())


def test_generator_refuses_attached_head_and_tracked_export_attributes(tmp_path: Path) -> None:
    repo, sha = _repo(tmp_path / "repo")
    output = _outdir(tmp_path, "out")
    _git(repo, "checkout", "-b", "testing-parent", sha)
    with pytest.raises(package.Refused, match="detached"):
        package.generate(repo, sha, output)
    _put(repo, ".gitattributes", b"README.md export-ignore\n")
    _git(repo, "add", "--", ".gitattributes")
    _git(repo, "commit", "-m", "Unacceptable export instructions")
    attributed = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "--detach", attributed)
    with pytest.raises(package.Refused, match="export attributes"):
        package.generate(repo, attributed, output)
    assert not list(output.iterdir())


def test_pin_mismatch_even_when_both_local_files_were_replaced(
    candidate: tuple[Path, str, Path, Path, str],
    tmp_path: Path,
) -> None:
    _, sha, archive, manifest, digest = candidate

    def alter(member: tarfile.TarInfo, raw: bytes) -> list[tuple[tarfile.TarInfo, bytes]]:
        return [(member, b"different bytes\n" if member.name == "DeepNull/README.md" else raw)]

    counterfeit = tmp_path / "different.tar"
    _replace_tar(archive, counterfeit, sha, alter)
    misleading = tmp_path / "misleading.json"
    with counterfeit.open("rb") as stream:
        misleading.write_bytes(package.describe(stream, sha))
    with pytest.raises(package.Refused, match="differs from its pin"):
        package.verify(counterfeit, misleading, sha, digest)
    with pytest.raises(package.Refused, match="exact Git SHA"):
        package.verify(archive, manifest, "a" * 40, digest)
    with pytest.raises(package.Refused, match="archive and pinned"):
        package.verify(counterfeit, manifest, sha, digest)
    with pytest.raises(package.Refused, match="differs from its pin"):
        package.verify(archive, manifest, sha, "a" * 64)


@pytest.mark.parametrize(
    ("case", "diagnostic"),
    [
        ("required", "missing required"),
        ("missing-fixture-launcher", "missing required"),
        ("different-shell-path", "outside the private package contract"),
        ("missing-schema", "missing required"),
        ("schema", "OpenAPI"),
        ("duplicate-schema", "duplicate OpenAPI"),
        ("missing-migration", "complete chain"),
        ("runtime-head", "head disagree"),
        ("traversal", "unsafe source"),
        ("duplicate", "duplicate or too many"),
        ("case-fold", "duplicate or too many"),
        ("symlink", "link, nonregular"),
        ("hardlink", "link, nonregular"),
        ("setuid", "link, nonregular"),
    ],
)
def test_structurally_refuses_bad_archive_content(
    candidate: tuple[Path, str, Path, Path, str],
    tmp_path: Path,
    case: str,
    diagnostic: str,
) -> None:
    _, sha, archive, manifest, digest = candidate

    def alter(member: tarfile.TarInfo, raw: bytes) -> list[tuple[tarfile.TarInfo, bytes]]:
        name = member.name.removeprefix("DeepNull/")
        if name == package._FIXTURE_LAUNCHER:
            if case == "missing-fixture-launcher":
                return []
            if case == "different-shell-path":
                member.name = "DeepNull/tools/other.sh"
        if case == "missing-schema" and name == package._OPENAPI:
            return []
        if case in {"schema", "duplicate-schema"} and name == package._OPENAPI:
            return [(member, b"{}" if case == "schema" else b'{"paths":{},"paths":{}}')]
        if case == "missing-migration" and name == "migrations/versions/p01_0001.py":
            return []
        if case == "runtime-head" and name == package._SCHEMA_SOURCE:
            return [(member, b'SCHEMA_REVISION = "p01_0001"\n')]
        if name != "README.md":
            return [(member, raw)]
        if case == "required":
            return []
        if case == "traversal":
            member.name = "DeepNull/docs/../README.md"
        if case in {"symlink", "hardlink"}:
            member.type = tarfile.SYMTYPE if case == "symlink" else tarfile.LNKTYPE
            member.linkname = "DeepNull/AGENTS.md"
            return [(member, b"")]
        if case == "setuid":
            member.mode = 0o4644
        if case == "duplicate":
            return [(member, raw), (member, raw)]
        return [(member, raw)]

    bad = tmp_path / "broken.tar"
    if case == "case-fold":
        # Git path order puts the root README before docs; insert the pair into docs instead.
        def casefold(member: tarfile.TarInfo, raw: bytes) -> list[tuple[tarfile.TarInfo, bytes]]:
            if member.name != "DeepNull/docs/blockers.md":
                return [(member, raw)]
            duplicate = tarfile.TarInfo("DeepNull/docs/Blockers.md")
            duplicate.mode = 0o644
            return [(member, raw), (duplicate, raw)]

        _replace_tar(archive, bad, sha, casefold)
    else:
        _replace_tar(archive, bad, sha, alter)
    with pytest.raises(package.Refused, match=diagnostic):
        package.verify(bad, manifest, sha, digest)


def test_truncated_overbound_or_extra_data_and_local_links_fail(
    candidate: tuple[Path, str, Path, Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sha, archive, manifest, digest = candidate
    bad = tmp_path / "bad.tar"
    original = archive.read_bytes()
    with tarfile.open(archive, mode="r:") as parse:
        parse.getmembers()
        bad.write_bytes(original[: parse.offset + 512])
    with pytest.raises(package.Refused, match="truncated"):
        package.verify(bad, manifest, sha, digest)
    bad.write_bytes(original + b"x")
    with pytest.raises(package.Refused, match="trailing"):
        package.verify(bad, manifest, sha, digest)
    with monkeypatch.context() as cap:
        cap.setattr(package, "_MAX_TAR", len(original) - 1)
        with pytest.raises(package.Refused, match="bounded"):
            package.verify(archive, manifest, sha, digest)
    symlink = tmp_path / "linked.tar"
    symlink.symlink_to(archive)
    with pytest.raises(OSError):
        package.verify(symlink, manifest, sha, digest)
    os.link(manifest, tmp_path / "manifest-second-link")
    with pytest.raises(package.Refused, match="regular file"):
        package.verify(archive, manifest, sha, digest)


@pytest.mark.parametrize("name", [package._ARCHIVE, package._MANIFEST])
def test_outputs_never_clobber_existing_names_or_leave_half_a_new_package(
    candidate: tuple[Path, str, Path, Path, str],
    tmp_path: Path,
    name: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, sha, _, _, _ = candidate
    output = _outdir(tmp_path, "protected")
    existing = output / name
    existing.write_bytes(_SECRET)
    code = package.main(
        ["generate", "--repo", str(repo), "--commit", sha, "--output-dir", str(output)]
    )
    assert code == 2 and list(output.iterdir()) == [existing] and existing.read_bytes() == _SECRET
    err = capsys.readouterr()
    assert not err.out and _SECRET.decode() not in err.err and str(output) not in err.err


def test_redacts_bad_argv(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        package.main([_SECRET.decode()])
    assert exc.value.code == 2 and _SECRET.decode() not in capsys.readouterr().err


def test_output_symlink_does_not_redirect_or_replace_any_file(
    candidate: tuple[Path, str, Path, Path, str],
    tmp_path: Path,
) -> None:
    repo, sha, _, _, _ = candidate
    output = _outdir(tmp_path, "output")
    outside = tmp_path / "outside"
    outside.write_bytes(_SECRET)
    linked = output / package._MANIFEST
    linked.symlink_to(outside)
    with pytest.raises(OSError):
        package.generate(repo, sha, output)
    assert list(output.iterdir()) == [linked] and linked.is_symlink()
    assert outside.read_bytes() == _SECRET
