"""Resolve the installed board ceiling and capture the requested load spans."""

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path


@dataclass(frozen=True)
class Image:
    board: str
    revision: str
    part: str
    policy_sha256: str
    start: int
    end: int
    spans: tuple[tuple[int, bytes], ...]
    probe_uid: str | None


def integer(value: object) -> int:
    if type(value) is not int:
        raise ValueError("Expected an integer in flash request")
    return value


def _identity(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def capture(path: Path, size: int, digest: str) -> bytes:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Expected an absolute regular span file without symlinks")
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_size != size:
        raise ValueError("Span file type or length differs")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        if _identity(os.fstat(fd)) != _identity(before):
            raise ValueError("Span file changed before capture")
        data = src.read(size + 1)
        if _identity(os.fstat(fd)) != _identity(before) or _identity(path.lstat()) != _identity(
            before
        ):
            raise ValueError("Span file changed during capture")
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Span content differs from the requested image")
    return data


def read_request(request: dict) -> Image:
    keys = {
        "schema_version",
        "board",
        "revision",
        "policy_sha256",
        "start",
        "end",
        "spans",
        "probe_class",
        "probe_uid",
    }
    if (
        not isinstance(request, dict)
        or request.keys() != keys
        or integer(request["schema_version"]) != 1
    ):
        raise ValueError("Invalid flash request schema")
    raw = files("neuralspotx").joinpath("cmake/flash/apollo3p/apollo3p_evb.json").read_bytes()
    policy = json.loads(raw)
    digest = hashlib.sha256(raw).hexdigest()
    if (request["board"], request["revision"], request["policy_sha256"]) != (
        policy["board"],
        policy["revision"],
        digest,
    ):
        raise ValueError("Unknown board revision or policy digest; rebuild with matching packages")
    start, end = integer(request["start"]), integer(request["end"])
    if not policy["application_start"] <= start < end <= policy["application_end"]:
        raise ValueError("Requested interval exceeds the board policy")
    uid = request["probe_uid"]
    if request["probe_class"] != "jlink" or (
        uid is not None and (not isinstance(uid, str) or not uid)
    ):
        raise ValueError("Expected the qualified J-Link probe class and an optional exact UID")
    spans = []
    cursor = start
    if not isinstance(request["spans"], list) or not request["spans"]:
        raise ValueError("Expected at least one flash span")
    for record in request["spans"]:
        if not isinstance(record, dict) or record.keys() != {"address", "size", "path", "sha256"}:
            raise ValueError("Invalid image span")
        address, size = integer(record["address"]), integer(record["size"])
        if size <= 0 or not cursor <= address < address + size <= end:
            raise ValueError("Overlapping, unordered or out-of-range image spans")
        spans.append((address, capture(Path(record["path"]), size, record["sha256"])))
        cursor = address + size
    return Image(
        policy["board"], policy["revision"], policy["part"], digest, start, end, tuple(spans), uid
    )
