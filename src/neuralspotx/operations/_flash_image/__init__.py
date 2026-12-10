"""Capture a completed physical build for a runner without opening hardware."""

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from ..._errors import NSXConfigError
from ...board_descriptors import BoardDescriptorError, load_board_for_app
from .._cmake_cache import read_owned_cache
from ._elf import LoadSpan, check_binary, load_spans

_POLICY_ROOT = Path(__file__).resolve().parents[2] / "cmake/flash"
_POLICY_SCHEMA = 3


@dataclass(frozen=True, slots=True)
class FlashPolicy:
    soc: str
    parts: tuple[str, ...]  # qualified parts; the worker identifies the fitted one
    application_start: int
    application_end: int


@dataclass(frozen=True, slots=True)
class FlashImage:
    artifact: Path
    policy: FlashPolicy
    policy_sha256: str
    target: str
    configuration: str
    spans: tuple[LoadSpan, ...]


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _capture(build: Path, relative: str, files: dict[Path, tuple[int, ...]]) -> bytes:
    path = build / relative
    if (
        PureWindowsPath(relative).anchor
        or ".." in Path(relative).parts
        or not path.is_relative_to(build)
        or path.resolve() != path
    ):
        raise NSXConfigError("Expected a regular build-owned flash input.")
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise NSXConfigError("Expected a regular build-owned flash input.")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        # Windows path and handle metadata can report different timestamps.
        # Compare file IDs across views, and timestamps within each view.
        if not os.path.samestat(opened, before):
            raise NSXConfigError("Flash input changed during capture.")
        data = stream.read()
        if _identity(os.fstat(stream.fileno())) != _identity(opened):
            raise NSXConfigError("Flash input changed during capture.")
    files[path] = _identity(before)
    return data


def _record(data: bytes) -> dict[str, object]:
    record = json.loads(data)
    if (
        not isinstance(record, dict)
        or type(record.get("schema_version")) is not int
        or record["schema_version"] != 1
    ):
        raise NSXConfigError("Unsupported flash handoff schema; regenerate with a compatible NSX.")
    return record


def _text(record: dict[str, object], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise NSXConfigError(f"Invalid flash handoff field: {key}")
    return value


def _integer(record: dict[str, object], key: str) -> int:
    value = record.get(key)
    if type(value) is not int:
        raise NSXConfigError(f"Invalid flash policy field: {key}")
    return value


def _soc(source: Path, board: str) -> str:
    try:
        descriptor = load_board_for_app(board, source)
    except BoardDescriptorError as exc:
        raise NSXConfigError(f"Cannot read the {board} board descriptor: {exc}") from exc
    if descriptor is None:
        raise NSXConfigError(f"No board descriptor for {board}.")
    return descriptor.soc


def _policy_path(soc: str) -> Path:
    policy_path = _POLICY_ROOT / f"{soc}.json"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", soc) or not policy_path.is_file():
        raise NSXConfigError(f"No qualified flash image policy for the {soc} SoC.")
    return policy_path


def _verified_policy(soc: str, data: bytes) -> FlashPolicy:
    spec = json.loads(data)
    if (
        not isinstance(spec, dict)
        or type(spec.get("schema_version")) is not int
        or spec["schema_version"] != _POLICY_SCHEMA
    ):
        raise NSXConfigError(
            f"Unsupported flash policy schema_version, expected {_POLICY_SCHEMA}; reinstall NSX."
        )
    if _text(spec, "soc") != soc:
        raise NSXConfigError(f"Flash policy declares the wrong SoC for {soc}.")
    parts = spec.get("parts")
    if not isinstance(parts, list) or not parts or not all(isinstance(p, str) for p in parts):
        raise NSXConfigError("Invalid flash policy field: parts")
    return FlashPolicy(
        soc,
        tuple(parts),
        _integer(spec, "application_start"),
        _integer(spec, "application_end"),
    )


def preflight_policy(source: Path, board: str) -> None:
    """Check that the board's SoC has a flash policy before a requested dependency update."""
    try:
        soc = _soc(source.resolve(), board)
        _verified_policy(soc, _policy_path(soc).read_bytes())
    except (OSError, ValueError) as exc:
        raise NSXConfigError(f"Cannot verify board flash policy: {exc}") from exc


def flash_receipt(target: str) -> str:
    """Ninja byproduct of a registered link; never execute a user-named utility target."""
    if not re.fullmatch(r"[A-Za-z0-9_+.-]+", target) or target in {".", ".."}:
        raise NSXConfigError("Invalid flash handoff target.")
    return f"nsx/flash/{target}/image.json"


def capture_flash_image(source: Path, build: Path, board: str, target: str) -> FlashImage:
    """Capture immutable load spans after a successful build of the selected target."""
    source, build = source.resolve(), build.resolve()
    soc = _soc(source, board)
    policy_path = _policy_path(soc)
    manifest = flash_receipt(target)
    files: dict[Path, tuple[int, ...]] = {}
    try:
        files[build / "CMakeCache.txt"] = _identity((build / "CMakeCache.txt").lstat())
        cache = read_owned_cache(source, build)
        if not (build / manifest).is_file():
            raise NSXConfigError(
                "Missing flash handoff. For a legacy app, refresh generated build support with "
                "'nsx sync', then configure and rebuild the "
                "selected GCC target in a fresh build directory."
            )
        record = _record(_capture(build, manifest, files))
        config = _text(record, "configuration")
        generation = _text(record, "generation")
        # Legacy CMake glue can reuse a build directory and leave old receipts behind.
        graph = _capture(build, "build.ninja", files)
        source_path = Path(_text(record, "source"))
        build_path = Path(_text(record, "build"))
        if (
            not re.fullmatch("[0-9a-f]{32}", generation)
            or record.get("board") != board
            or record.get("target") != target
            or not source_path.is_absolute()
            or source_path.resolve() != source
            or not build_path.is_absolute()
            or build_path.resolve() != build
            or hashlib.sha256(graph).hexdigest() != record.get("graph_sha256")
            or f"-DGENERATION={generation}".encode() not in graph
            or cache.get("CMAKE_GENERATOR") != "Ninja"
            or cache.get("NSX_BOARD") != board
            or cache.get("CMAKE_BUILD_TYPE", "") != config
        ):
            raise NSXConfigError(
                "Stale flash handoff or wrong board, target or configuration; rebuild."
            )
        policy_data = policy_path.read_bytes()
        digest = hashlib.sha256(policy_data).hexdigest()
        if record.get("policy_sha256") != digest:
            raise NSXConfigError(
                f"The build's flash policy is not the installed NSX policy for the {soc} "
                "SoC; refresh and rebuild the app."
            )
        policy = _verified_policy(soc, policy_data)

        def artifact(kind: str) -> bytes:
            try:
                data = _capture(build, _text(record, kind), files)
            except FileNotFoundError as exc:
                raise NSXConfigError(
                    f"Missing flash {kind}; remove {manifest} from the build directory and rebuild."
                ) from exc
            if hashlib.sha256(data).hexdigest() != record.get(f"{kind}_sha256"):
                raise NSXConfigError(
                    f"Flash {kind} differs from the completed link; remove {manifest} and rebuild."
                )
            return data

        spans = load_spans(artifact("elf"), policy.application_start, policy.application_end)
        if "bin" in record or "bin_sha256" in record:
            check_binary(artifact("bin"), policy.application_start, spans)
        if any(
            path.resolve() != path or _identity(path.lstat()) != identity
            for path, identity in files.items()
        ):
            raise NSXConfigError("Flash input changed during capture; rebuild and retry.")
        return FlashImage(build / _text(record, "elf"), policy, digest, target, config, spans)
    except (OSError, ValueError) as exc:
        raise NSXConfigError(f"Cannot capture flash image; configure and rebuild: {exc}") from exc
