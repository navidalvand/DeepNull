#!/usr/bin/env python3
"""Build and independently verify an exact, private DeepNull source candidate."""

from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Never

_ARCHIVE = "deepnull-source.tar"
_MANIFEST = "deepnull-source-manifest.json"
_MAX_TAR = 16 * 1024 * 1024
_MAX_FILE = 2 * 1024 * 1024
_MAX_MANIFEST = 16 * 1024
_MAX_MEMBERS = 1024
_BLOCK = 512
_CHUNK = 64 * 1024
_ZERO = bytes(_BLOCK)
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SHA = re.compile(r"[0-9a-f]{64}")
_REV = re.compile(r"p[0-9]{2}_[0-9]{4}")
_PART = re.compile(r"[A-Za-z0-9._-]{1,128}")
_MIGRATIONS = "migrations/versions/"
_SCHEMA_SOURCE = "src/deepnull/storage/postgres.py"
_OPENAPI = "src/deepnull/api/openapi.v1.json"
_FIXTURE_LAUNCHER = "tools/fixture_local_compose.sh"
_REQUIRED = (
    ".env.example",
    ".github/workflows/ci.yml",
    ".python-version",
    "AGENTS.md",
    "Dockerfile",
    "Makefile",
    "README.md",
    "alembic.ini",
    "compose.fixture-evaluation.yaml",
    "compose.yaml",
    "configs/defaults.yaml",
    "configs/sources.yaml",
    "docs/blockers.md",
    "docs/fixture-acceptance.md",
    "docs/runbook.md",
    "docs/specifications/DeepNull_Final_Engineering_Roadmap_v2.md",
    "docs/specifications/DeepNull_Master_Product_Engineering_Specification_v3.md",
    "docs/threat-model.md",
    "migrations/env.py",
    "pyproject.toml",
    _OPENAPI,
    _SCHEMA_SOURCE,
    _FIXTURE_LAUNCHER,
    "uv.lock",
)
_TOP_FILES = frozenset(_REQUIRED) | {".dockerignore", ".gitignore", ".gitleaksignore"}
_TOP_DIRS = {".github", "configs", "docs", "migrations", "src", "tests", "tools"}
_SOURCE_SUFFIXES = {".json", ".mako", ".md", ".py", ".yaml", ".yml"}
_ROUTES = {
    "/health/ready",
    "/v1/status",
    "/v1/market/latest",
    "/v1/forecast/latest",
    "/v1/forecasts",
    "/v1/forecasts/{forecast_id}",
    "/v1/evaluation",
    "/v1/news",
}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_GIT_ENV = {
    "LC_ALL": "C",
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}


class Refused(ValueError):
    """Fixed local diagnostic, never a path, secret, subprocess error or file content."""


def _must(valid: object, failure: str) -> None:
    if not valid:
        raise Refused(failure)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n"
    ).encode()


def _git(args: list[str], maximum: int, stream: BinaryIO | None = None) -> bytes:
    deadline = time.monotonic() + 20
    chunks = bytearray()
    count = 0
    with subprocess.Popen(
        [
            "/usr/bin/git",
            "-c",
            "protocol.allow=never",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.attributesFile=/dev/null",
            "-c",
            "tar.umask=0022",
            *args,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_GIT_ENV,
    ) as child:
        assert child.stdout is not None
        try:
            while True:
                seconds = deadline - time.monotonic()
                if seconds <= 0 or not select.select([child.stdout], [], [], seconds)[0]:
                    raise Refused("local Git operation exceeded its deadline")
                chunk = os.read(child.stdout.fileno(), min(_CHUNK, maximum - count + 1))
                if not chunk:
                    break
                count += len(chunk)
                _must(count <= maximum, "local Git output exceeded its bound")
                if stream is None:
                    chunks.extend(chunk)
                else:
                    stream.write(chunk)
            _must(
                child.wait(timeout=max(deadline - time.monotonic(), 0.001)) == 0,
                "local Git did not resolve the exact source",
            )
        finally:
            if child.poll() is None:
                child.kill()
    return bytes(chunks)


@contextmanager
def _directory(path: Path, *, private: bool = False) -> Iterator[int]:
    absolute = path.absolute()
    _must(".." not in absolute.parts and len(absolute.parts) <= 64, "unsafe local directory")
    uid = os.geteuid()
    fd = os.open("/", _DIR_FLAGS)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            _must(
                info.st_uid in (0, uid)
                and (mode & 0o022 == 0 or (info.st_uid == 0 and mode & stat.S_ISVTX)),
                "unsafe local directory",
            )
        if private:
            info = os.fstat(fd)
            _must(
                info.st_uid == uid and stat.S_IMODE(info.st_mode) == 0o700,
                "use an existing owner-owned mode-0700 output directory",
            )
        yield fd
    finally:
        os.close(fd)


def _identity(info: os.stat_result, maximum: int) -> tuple[int, ...]:
    _must(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and not info.st_mode & 0o022
        and 0 < info.st_size <= maximum,
        "expected one bounded private regular file",
    )
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


@contextmanager
def _input(path: Path, maximum: int) -> Iterator[BinaryIO]:
    with _directory(path.parent) as parent:
        fd = os.open(path.name, _FILE_FLAGS, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            identity = _identity(os.fstat(stream.fileno()), maximum)
            yield stream
            _must(
                identity
                == _identity(os.fstat(stream.fileno()), maximum)
                == _identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False), maximum),
                "local evidence changed during verification",
            )


def _path(name: str, *, directory: bool, seen_dirs: set[str]) -> str:
    parts = name.split("/")
    _must(
        len(name) <= 255
        and 1 <= len(parts) <= 24
        and parts[0] == "DeepNull"
        and all(_PART.fullmatch(part) and part not in {".", ".."} for part in parts),
        "unsafe source archive member path",
    )
    relative = "/".join(parts[1:])
    if relative == "":
        _must(directory, "source archive requires its sole root directory")
        return relative
    _must("/".join(parts[1:-1]) in seen_dirs, "source archive parent is missing or not a directory")
    if directory or len(parts) > 2:
        allowed = parts[1] in _TOP_DIRS and (
            directory or relative == _FIXTURE_LAUNCHER or Path(parts[-1]).suffix in _SOURCE_SUFFIXES
        )
    else:
        allowed = relative in _TOP_FILES
    _must(
        allowed
        and not any(
            part.casefold() in {".git", ".venv", "__pycache__", "artifacts", "data", "secrets"}
            or (part.casefold().startswith(".env") and relative != ".env.example")
            for part in parts[1:]
        ),
        "source archive member is outside the private package contract",
    )
    return relative


def _fields(source: bytes, names: set[str]) -> dict[str, object]:
    result: dict[str, object] = {}
    value: ast.expr | None
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in names:
                _must(
                    target.id not in result and isinstance(value, ast.Constant),
                    "migration identity is not a unique literal",
                )
                assert isinstance(value, ast.Constant)
                result[target.id] = value.value
    _must(result.keys() == names, "required migration identity is absent")
    return result


def _migration(files: dict[str, bytes]) -> dict[str, str]:
    edges: dict[str, str | None] = {}
    for path, data in files.items():
        if not path.startswith(_MIGRATIONS):
            continue
        _must(
            path.removeprefix(_MIGRATIONS).count("/") == 0 and path.endswith(".py"),
            "unexpected versioned migration member",
        )
        values = _fields(data, {"revision", "down_revision"})
        rev, prior = values["revision"], values["down_revision"]
        _must(
            isinstance(rev, str)
            and _REV.fullmatch(rev)
            and rev not in edges
            and (prior is None or (isinstance(prior, str) and _REV.fullmatch(prior))),
            "invalid or duplicate migration identity",
        )
        assert isinstance(rev, str) and (prior is None or isinstance(prior, str))
        edges[rev] = prior
    heads = set(edges) - set(edges.values())
    _must(len(heads) == 1, "exactly one migration head is required")
    head = next(iter(heads))
    chain: list[str] = []
    cursor: str | None = head
    while cursor is not None:
        _must(cursor in edges and cursor not in chain, "migration graph is not one complete chain")
        chain.append(cursor)
        cursor = edges[cursor]
    _must(
        len(chain) == len(edges)
        and _fields(files[_SCHEMA_SOURCE], {"SCHEMA_REVISION"}) == {"SCHEMA_REVISION": head},
        "migration graph and runtime head disagree",
    )
    versions = {path: _sha(data) for path, data in files.items() if path.startswith(_MIGRATIONS)}
    return {"head": head, "graph_and_files_sha256": _sha(_canonical([edges, versions]))}


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    _must(len(values) == len(pairs), "duplicate OpenAPI key")
    return values


def _invalid_constant(_: str) -> Never:
    raise Refused("nonfinite OpenAPI number")


def _openapi(raw: bytes) -> dict[str, str]:
    data = json.loads(
        raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant
    )
    _must(
        isinstance(data, dict)
        and data.get("openapi") == "3.1.0"
        and isinstance(data.get("info"), dict)
        and data["info"].get("version") == "1.0.0"
        and isinstance(data.get("paths"), dict)
        and all(
            isinstance(data["paths"].get(path), dict)
            and isinstance(data["paths"][path].get("get"), dict)
            for path in _ROUTES
        ),
        "required owner OpenAPI schema or read routes are absent",
    )
    return {"version": "1.0.0", "format": "3.1.0", "sha256": _sha(raw)}


def describe(stream: BinaryIO, commit: str) -> bytes:
    """Derive canonical evidence from a bounded USTAR stream; never extract a member."""
    _must(_COMMIT.fullmatch(commit), "an exact lowercase full Git SHA is required")
    checksum = hashlib.sha256()
    size = 0

    def read(wanted: int, *, exact: bool = True) -> bytes:
        nonlocal size
        block = stream.read(wanted)
        size += len(block)
        _must(
            size <= _MAX_TAR and (not exact or len(block) == wanted),
            "source archive exceeded its bound or is truncated",
        )
        checksum.update(block)
        return block

    def header(block: bytes) -> tarfile.TarInfo:
        _must(
            block[257:265] == tarfile.POSIX_MAGIC,
            "source archive is not the fixed Git USTAR format",
        )
        return tarfile.TarInfo.frombuf(block, "ascii", "strict")

    global_header = header(read(_BLOCK))
    comment = f"52 comment={commit}\n".encode("ascii")
    _must(
        global_header.type == tarfile.XGLTYPE
        and global_header.name == "pax_global_header"
        and global_header.size == len(comment)
        and read(_BLOCK) == comment.ljust(_BLOCK, b"\x00"),
        "source archive does not bind the exact Git SHA",
    )
    names: set[str] = set()
    directories: set[str] = set()
    hashes: dict[str, str] = {}
    metadata: dict[str, bytes] = {}
    while (block := read(_BLOCK)) != _ZERO:
        member = header(block)
        folder = member.type == tarfile.DIRTYPE
        _must(
            (folder or member.type == tarfile.REGTYPE)
            and member.mode in (0o644, 0o755)
            and not member.linkname
            and 0 <= member.size <= _MAX_FILE
            and (not folder or member.size == 0),
            "source archive contains a link, nonregular or oversized member",
        )
        path = _path(member.name, directory=folder, seen_dirs=directories)
        key = path.casefold()
        _must(
            key not in names and len(names) < _MAX_MEMBERS, "duplicate or too many source members"
        )
        names.add(key)
        if folder:
            directories.add(path)
            continue
        capture = path in {_OPENAPI, _SCHEMA_SOURCE} or path.startswith(_MIGRATIONS)
        digest = hashlib.sha256()
        held = bytearray()
        for offset in range(0, member.size, _CHUNK):
            content = read(min(_CHUNK, member.size - offset))
            digest.update(content)
            if capture:
                held.extend(content)
        padding = -member.size % _BLOCK
        _must(read(padding) == bytes(padding), "source archive padding is invalid")
        hashes[path] = digest.hexdigest()
        if capture:
            metadata[path] = bytes(held)
    _must(read(_BLOCK) == _ZERO, "source archive end marker is invalid")
    while block := read(_CHUNK, exact=False):
        _must(not any(block), "source archive has trailing data")
    _must(
        size % _BLOCK == 0 and set(_REQUIRED) <= hashes.keys(),
        "source archive is truncated or missing required package files",
    )
    return _canonical(
        {
            "schema": "deepnull.owner-testing-source.v1",
            "scope": "PRIVATE_FIXTURE_COLLECT_ONLY",
            "authority": "SOURCE_BYTES_ONLY_NOT_SIGNED_NOT_CI_APPROVAL_NOT_DEPLOYMENT_PERMISSION",
            "source_commit": commit,
            "archive": {"sha256": checksum.hexdigest(), "size_bytes": size, "files": len(hashes)},
            "required_file_sha256": {path: hashes[path] for path in _REQUIRED},
            "migration": _migration(metadata),
            "openapi": _openapi(metadata[_OPENAPI]),
        }
    )


def _export(repo: Path, commit: str, area: Path, archive: BinaryIO) -> None:
    args = ["-C", str(repo.absolute())]
    _must(
        _git([*args, "rev-parse", "--verify", "HEAD"], 128) == (commit + "\n").encode()
        and _git([*args, "rev-parse", "--symbolic-full-name", "HEAD"], 128) == b"HEAD\n",
        "checkout must be detached at the exact requested SHA",
    )
    common = Path(
        os.fsdecode(
            _git([*args, "rev-parse", "--path-format=absolute", "--git-common-dir"], 4096).rstrip(
                b"\n"
            )
        )
    )
    objects = common / "objects"
    _must(
        common.is_absolute() and not any(ch in str(objects) for ch in "\r\n") and objects.is_dir(),
        "local Git object directory is unavailable",
    )
    store = area / "store"
    _git(["init", "--bare", "--template=", "--object-format=sha1", str(store)], 4096)
    (store / "objects/info/alternates").write_bytes(os.fsencode(objects) + b"\n")
    # The fresh bare store inherits no repository config, worktree attributes,
    # hooks, filters, remotes or replace refs. Tracked attribute files are not
    # part of this package contract either, including export-ignore/export-subst.
    isolated = [f"--git-dir={store}"]
    tree = _git([*isolated, "ls-tree", "-r", "-z", commit], 512 * 1024)
    _must(
        not any(
            item.partition(b"\t")[2].rsplit(b"/", 1)[-1] == b".gitattributes"
            for item in tree.split(b"\x00")
            if item
        ),
        "tracked export attributes are not supported",
    )
    _git([*isolated, "archive", "--format=tar", "--prefix=DeepNull/", commit], _MAX_TAR, archive)


def generate(repo: Path, commit: str, output: Path) -> str:
    """Write new 0600 fixed-name files only into a protected output directory."""
    _must(_COMMIT.fullmatch(commit), "an exact lowercase full Git SHA is required")
    with (
        _directory(output, private=True) as destination,
        tempfile.TemporaryDirectory() as area,
        tempfile.TemporaryFile(dir=area) as archive,
    ):
        _export(repo, commit, Path(area), archive)
        archive.seek(0)
        manifest = describe(archive, commit)
        archive.seek(0)
        created: list[str] = []
        try:
            for name in (_ARCHIVE, _MANIFEST):
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=destination,
                )
                created.append(name)
                with os.fdopen(fd, "wb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    if name == _ARCHIVE:
                        shutil.copyfileobj(archive, handle, _CHUNK)
                    else:
                        handle.write(manifest)
                    handle.flush()
                    os.fsync(handle.fileno())
        except BaseException:
            for name in created:
                os.unlink(name, dir_fd=destination)
            raise
    return _sha(manifest)


def verify(archive: Path, manifest: Path, commit: str, expected_digest: str) -> None:
    """Check independently trusted pins and recompute all metadata; no Git required."""
    _must(
        _COMMIT.fullmatch(commit) and _SHA.fullmatch(expected_digest),
        "supply the exact Git SHA and independently trusted manifest SHA-256",
    )
    with _input(manifest, _MAX_MANIFEST) as pinned:
        declared = pinned.read(_MAX_MANIFEST + 1)
        _must(
            hmac.compare_digest(_sha(declared), expected_digest),
            "manifest SHA-256 differs from its pin",
        )
        with _input(archive, _MAX_TAR) as stream:
            measured = describe(stream, commit)
        _must(
            hmac.compare_digest(declared, measured), "archive and pinned source manifest disagree"
        )


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "release source manifest: invalid arguments; use --help\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest="mode", required=True)
    build = modes.add_parser("generate", allow_abbrev=False)
    build.add_argument("--repo", type=Path, default=Path.cwd())
    build.add_argument("--commit", required=True)
    build.add_argument("--output-dir", type=Path, required=True)
    check = modes.add_parser("verify", allow_abbrev=False)
    check.add_argument("--commit", required=True)
    check.add_argument("--manifest-sha256", required=True)
    check.add_argument("--archive", type=Path, required=True)
    check.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.mode == "generate":
            digest = generate(args.repo, args.commit, args.output_dir)
            status = "SOURCE_PACKAGE_CREATED_NOT_APPROVED"
        else:
            digest = args.manifest_sha256
            verify(args.archive, args.manifest, args.commit, digest)
            status = "PINNED_SOURCE_BYTES_VERIFIED_NOT_APPROVED"
    except Refused as exc:
        print(f"release source manifest: {exc}", file=sys.stderr)
        return 2
    except (
        OSError,
        ValueError,
        tarfile.TarError,
        SyntaxError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        print(
            "release source manifest: invalid, unsafe or unavailable local package input",
            file=sys.stderr,
        )
        return 2
    print(
        _canonical({"status": status, "source_commit": args.commit, "manifest_sha256": digest})
        .decode()
        .rstrip()
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
