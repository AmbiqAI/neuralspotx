"""Adapt a verified NSX build to the optional Apollo worker."""

import hashlib
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import _pyocd
from .._device_packs import APOLLO_DFP
from .._errors import NSXConfigError, NSXError, NSXTimeoutError
from .._pyocd._compat import UnsupportedPyOCDError, supported_version, unsupported_message
from .._pyocd._flash_profile import flash_profile
from ..models import PyOcdFlashResult
from ..subprocess_utils import _effective_timeout, run_capture
from ._cmake_cache import read_owned_cache
from ._debug_backend import DebugBuild, LineCallback, PreparedFlash, ProbeRequest
from ._debug_workflow import OwnedBuild
from ._flash_image import FlashImage, capture_flash_image, flash_receipt, preflight_policy

# Attach, pack registration and loader setup; the bench needs well under half of this.
_WORKER_BASE_SECONDS = 60.0


def worker_timeout(image: FlashImage) -> float:
    """Budget the worker by the erase sectors the image touches, each read, written and verified."""
    try:
        profile = flash_profile(image.policy.parts[0])  # the SoC's parts share sector timing
    except ValueError as exc:
        raise NSXConfigError(str(exc)) from exc
    size = profile.sector_size
    sectors = set()
    for span in image.spans:
        sectors.update(range(span.address // size, (span.address + len(span.data) - 1) // size + 1))
    return _WORKER_BASE_SECONDS + profile.sector_seconds * len(sectors)


def _require_runner() -> None:
    if sys.platform != "linux":
        raise NSXConfigError("Use a Linux host for the qualified Apollo pyOCD runner.")
    try:
        installed = version("pyocd")
    except PackageNotFoundError:
        installed = None
    if not supported_version(installed):
        raise NSXConfigError(unsupported_message(installed))


def list_pyocd_probes() -> tuple[_pyocd.ProbeInfo, ...]:
    """List connected J-Links by opaque ID and product without opening a target."""
    _require_runner()
    try:
        return _pyocd.list_probes()
    except (RuntimeError, ValueError, OSError) as exc:
        if f"{UnsupportedPyOCDError.__name__}: " in str(exc):
            # The worker found an incompatible pyOCD; its message names the remedy.
            raise NSXConfigError(f"pyOCD probe discovery failed: {exc}") from exc
        raise NSXError(
            f"pyOCD probe discovery failed: {exc}. Check SEGGER installation and USB permissions."
        ) from exc


def preflight_update(target: DebugBuild) -> None:
    """Refresh just the Ninja manifest, then query the current receipt before updating modules."""
    from ._debug_workflow import inspect_build

    receipt = flash_receipt(target.target)
    try:
        run_capture(["cmake", "--build", str(target.build), "--target", "build.ninja"])
        inspect_build(target.app, target.build, target.board, toolchain="gcc", inspect_jlink=False)
        preflight_policy(target.app, target.board)
        ninja = read_owned_cache(target.app, target.build).get("CMAKE_MAKE_PROGRAM")
        if not ninja:
            raise NSXConfigError("Missing Ninja program in the build cache; reconfigure.")
        run_capture([ninja, "-C", str(target.build), "-t", "query", receipt])
    except (OSError, subprocess.CalledProcessError) as exc:
        raise NSXConfigError(
            f"Cannot verify the configured graph or find a registered flash image for {target.target!r}. "
            "Select an executable registered by NSX or refresh the app helpers and reconfigure."
        ) from exc

    APOLLO_DFP.cached_bytes()  # Reject a missing or corrupt pack before updating dependencies.


class PyOcdFlash:
    def validate_probe(self, probe: ProbeRequest) -> None:
        _require_runner()

    def preflight(self, target: DebugBuild, owned: OwnedBuild, *, same_configuration: bool) -> None:
        preflight_policy(target.app, target.board)

    def prepare(self, target: DebugBuild) -> bool:
        return False  # The neutral GCC handoff is produced by the build itself.

    @contextmanager
    def capture(self, target: DebugBuild) -> Iterator[PreparedFlash]:
        image = capture_flash_image(target.app, target.build, target.board, target.target)
        with TemporaryDirectory(prefix="nsx-pyocd-") as directory:
            spans = []
            for index, span in enumerate(image.spans):
                path = Path(directory).resolve() / f"{index}.bin"
                path.write_bytes(span.data)
                spans.append(
                    _pyocd.FlashSpan(
                        span.address,
                        str(path),
                        len(span.data),
                        hashlib.sha256(span.data).hexdigest(),
                    )
                )

            def program(probe: ProbeRequest, on_line: LineCallback | None) -> PyOcdFlashResult:
                request = _pyocd.FlashRequest(
                    board=target.board,
                    soc=image.policy.soc,
                    policy_sha256=image.policy_sha256,
                    start=image.policy.application_start,
                    end=image.policy.application_end,
                    spans=tuple(spans),
                    probe_uid=probe.identity,
                )
                budget = _effective_timeout(None)
                timeout = worker_timeout(image) if budget is None else budget
                try:
                    result = _pyocd.flash(request, timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    command = exc.cmd if isinstance(exc.cmd, str) else " ".join(map(str, exc.cmd))
                    raise NSXTimeoutError(
                        f"pyOCD flash stopped after {timeout:.0f} s. Retry the same image with "
                        "the same probe to finish it, or set a longer --timeout.",
                        command=command,
                        timeout_s=timeout,
                    ) from exc
                except (OSError, ValueError, RuntimeError) as exc:
                    raise NSXError(f"pyOCD flash failed: {exc}") from exc
                return PyOcdFlashResult(
                    image.target,
                    image.artifact,
                    result.probe_uid,
                    result.part,
                    result.interface,
                    result.verified_image_bytes,
                    result.verified_sector_bytes,
                    result.programmed_sectors,
                    result.reset,
                )

            yield program
