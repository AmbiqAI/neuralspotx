"""Adapt a verified NSX build to the optional Apollo worker."""

import hashlib
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory

from .._errors import NSXConfigError, NSXError
from ..models import PyOcdFlashResult
from ..subprocess_utils import _effective_timeout, run_capture
from ._cmake_cache import read_owned_cache
from ._debug_backend import DebugBuild, LineCallback, PreparedFlash, ProbeRequest
from ._debug_workflow import OwnedBuild
from ._flash_image import capture_flash_image, flash_receipt, preflight_policy

_WORKER_VERSION = "0.1.0.dev1"


def _worker():
    if sys.platform != "linux":
        raise NSXConfigError("Use the qualified Linux host for the Apollo pyOCD worker.")
    for name, expected in (
        ("ambiq-pyocd-flash", _WORKER_VERSION),
        ("ambiq-device-packs", "0.1.0.dev0"),
        ("pyocd", "0.46.1"),
    ):
        try:
            installed = version(name)
        except PackageNotFoundError:
            installed = None
        if installed != expected:
            raise NSXConfigError(
                f"Expected {name}=={expected} in the nsx environment (found {installed or 'no installation'}). "
                "Install the qualified worker and pack from the candidate wheelhouse; see the pyOCD flash guide."
            )
    return import_module("ambiq_pyocd_flash")


def list_pyocd_probes() -> tuple[str, ...]:
    """List eligible opaque UIDs without opening a target."""
    worker = _worker()
    try:
        return worker.list_probe_ids()
    except (RuntimeError, ValueError, OSError) as exc:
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


class PyOcdFlash:
    def validate_probe(self, probe: ProbeRequest) -> None:
        _worker()

    def preflight(self, target: DebugBuild, owned: OwnedBuild, *, same_configuration: bool) -> None:
        preflight_policy(target.app, target.board)

    def prepare(self, target: DebugBuild) -> bool:
        return False  # The neutral GCC handoff is produced by the build itself.

    @contextmanager
    def capture(self, target: DebugBuild) -> Iterator[PreparedFlash]:
        image = capture_flash_image(target.app, target.build, target.board, target.target)
        worker = _worker()
        with TemporaryDirectory(prefix="nsx-pyocd-") as directory:
            spans = []
            for index, span in enumerate(image.spans):
                path = Path(directory).resolve() / f"{index}.bin"
                path.write_bytes(span.data)
                spans.append(
                    worker.FlashSpan(
                        span.address,
                        str(path),
                        len(span.data),
                        hashlib.sha256(span.data).hexdigest(),
                    )
                )

            def program(probe: ProbeRequest, on_line: LineCallback | None) -> PyOcdFlashResult:
                request = worker.FlashRequest(
                    board=image.policy.board,
                    revision=image.policy.revision,
                    policy_sha256=image.policy_sha256,
                    start=image.policy.application_start,
                    end=image.policy.application_end,
                    spans=tuple(spans),
                    probe_uid=probe.identity,
                )
                budget = _effective_timeout(None)
                try:
                    result = worker.flash(request, timeout=60 if budget is None else budget)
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
