"""Select the installed SoC policy and capture the requested load spans."""

import hashlib
import json
import os
import stat
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path

from ._connect import connect_profile
from ._flash_profile import flash_profile


@dataclass(frozen=True)
class Image:
    board: str
    soc: str
    parts: tuple[str, ...]  # candidates; the worker identifies the fitted part by CHIPPN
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


def packaged_policies() -> dict[str, dict]:
    """Index the installed SoC policies by SHA-256; no path comes from the request."""
    root = files("neuralspotx").joinpath("cmake/flash")
    policies = {}
    for entry in root.iterdir():
        if entry.name.endswith(".json") and entry.is_file():
            raw = entry.read_bytes()
            policies[hashlib.sha256(raw).hexdigest()] = json.loads(raw)
    return policies


def soc_parts(policy: dict) -> tuple[str, ...]:
    """The policy's parts. The session is opened before the chip is read, so they must share
    every connect and flash setting except the CHIPPN check."""
    parts = policy.get("parts")
    if not isinstance(parts, list) or not parts or not all(isinstance(p, str) for p in parts):
        raise ValueError("Invalid SoC policy parts")
    first = flash_profile(parts[0])
    for part in parts:
        profile = flash_profile(part)
        if connect_profile(part) != connect_profile(parts[0]) or replace(
            profile, chippn_mask=0, chippn_value=0
        ) != replace(first, chippn_mask=0, chippn_value=0):
            raise ValueError(f"{part} differs from {parts[0]} beyond its CHIPPN check")
    return tuple(parts)


def read_request(request: dict) -> Image:
    keys = {
        "schema_version",
        "board",
        "soc",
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
        or integer(request["schema_version"]) != 3
    ):
        raise ValueError("Invalid flash request schema")
    digest = request["policy_sha256"]
    policy = packaged_policies().get(digest) if isinstance(digest, str) else None
    if policy is None or request["soc"] != policy["soc"] or not isinstance(request["board"], str):
        raise ValueError("Unknown SoC or policy digest; rebuild with matching packages")
    parts = soc_parts(policy)
    if integer(policy["application_start"]) < flash_profile(parts[0]).floor:
        raise ValueError(
            "Refused before opening the probe: the SoC policy starts below the part's "
            "protected boot region"
        )
    start, end = integer(request["start"]), integer(request["end"])
    if not policy["application_start"] <= start < end <= policy["application_end"]:
        raise ValueError("Requested interval exceeds the SoC policy")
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
    return Image(request["board"], policy["soc"], parts, digest, start, end, tuple(spans), uid)
