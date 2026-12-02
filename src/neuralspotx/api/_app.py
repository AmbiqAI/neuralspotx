"""App-scoped operations: create, doctor, configure, build, flash, view, clean."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Literal, overload

from .. import operations
from .._io import Emitter, using_emitter
from ..constants import DEFAULT_BOARD
from ..models import DoctorReport, FlashResult, FlashRunner, PyOcdFlashResult, ResetResult
from ..subprocess_utils import timeout_budget
from ._request_arguments import request_arguments
from ._requests import (
    AppActionRequest,
    AppBuildRequest,
    AppCleanRequest,
    AppCreateRequest,
    AppFlashRequest,
    AppViewRequest,
    _FlashRunnerT,
)

PathLike = str | Path


@request_arguments(AppCreateRequest)
def create_app(
    app_dir: PathLike | AppCreateRequest,
    *,
    board: str = DEFAULT_BOARD,
    soc: str | None = None,
    force: bool = False,
    no_bootstrap: bool = False,
    template: str = "default",
    emit: Emitter | None = None,
) -> Path:
    """Create a new NSX app project.

    Args:
        app_dir: Either an app-root path or a typed request object.
        board: Target board identifier.
        soc: Optional SoC override.
        force: Allow writing into a non-empty app directory.
        no_bootstrap: Skip starter-module initialization.
        template: App template name (see ``operations.APP_TEMPLATES``).

    Returns:
        The resolved app-root :class:`pathlib.Path`. Suitable for
        chaining into :func:`configure_app`, :func:`build_app`, etc.
    """

    request = (
        app_dir
        if isinstance(app_dir, AppCreateRequest)
        else AppCreateRequest(
            app_dir=app_dir,
            board=board,
            soc=soc,
            force=force,
            no_bootstrap=no_bootstrap,
            template=template,
        )
    )
    with using_emitter(emit):
        return operations.create_app_impl(
            Path(request.app_dir).expanduser().resolve(),
            board=request.board,
            soc=request.soc,
            force=request.force,
            no_bootstrap=request.no_bootstrap,
            template=request.template,
        )


def doctor(*, emit: Emitter | None = None) -> DoctorReport:
    """Run the NSX environment diagnostics.

    Returns the structured :class:`DoctorReport`. Never raises on a
    failed check — embedders are expected to inspect ``report.ok`` and
    decide how to react. The CLI handler raises
    :class:`~neuralspotx._errors.NSXToolchainError` so ``nsx doctor``
    keeps its historic non-zero exit code.
    """

    with using_emitter(emit):
        return operations.doctor_impl()


@request_arguments(
    AppActionRequest,
    specializations=(AppBuildRequest, AppCleanRequest, AppFlashRequest, AppViewRequest),
)
def configure_app(
    app_dir: PathLike | AppActionRequest,
    *,
    board: str | None = None,
    build_dir: PathLike | None = None,
    toolchain: str | None = None,
    probe_serial: str | None = None,
    sdk_root: PathLike | None = None,
    frozen: bool = False,
    timeout_s: float | None = None,
    emit: Emitter | None = None,
) -> None:
    """Configure an app build directory with CMake.

    *timeout_s* sets a wall-clock budget for the underlying ``cmake``
    subprocess; the whole process group is killed on timeout.

    *frozen* verifies ``modules/`` against ``nsx.lock`` and raises on any
    drift instead of silently re-vendoring — see :class:`AppActionRequest`.
    """

    request = (
        app_dir
        if isinstance(app_dir, AppActionRequest)
        else AppActionRequest(
            app_dir=app_dir,
            board=board,
            build_dir=build_dir,
            toolchain=toolchain,
            probe_serial=probe_serial,
            sdk_root=sdk_root,
            frozen=frozen,
            timeout_s=timeout_s,
        )
    )
    with timeout_budget(request.timeout_s) as callbacks, using_emitter(callbacks.protect(emit)):
        operations.configure_app_impl(
            Path(request.app_dir).expanduser().resolve(),
            board=request.board,
            build_dir=Path(request.build_dir).expanduser().resolve() if request.build_dir else None,
            toolchain=request.toolchain,
            probe_serial=request.probe_serial,
            sdk_root=Path(request.sdk_root).expanduser().resolve() if request.sdk_root else None,
            frozen=request.frozen,
        )


@request_arguments(AppBuildRequest)
def build_app(
    app_dir: PathLike | AppBuildRequest,
    *,
    board: str | None = None,
    build_dir: PathLike | None = None,
    toolchain: str | None = None,
    target: str | None = None,
    jobs: int = 8,
    sdk_root: PathLike | None = None,
    frozen: bool = False,
    timeout_s: float | None = None,
    emit: Emitter | None = None,
    on_line: Callable[[str], None] | None = None,
) -> None:
    """Build an NSX app.

    *timeout_s* sets a wall-clock budget for each underlying
    ``cmake`` / ``ninja`` subprocess; the whole process group is killed
    on timeout.

    *frozen* verifies ``modules/`` against ``nsx.lock`` and raises on any
    drift before configure, Ninja regeneration or debug preparation.
    See :class:`AppActionRequest`.
    """

    request = (
        app_dir
        if isinstance(app_dir, AppBuildRequest)
        else AppBuildRequest(
            app_dir=app_dir,
            board=board,
            build_dir=build_dir,
            toolchain=toolchain,
            target=target,
            jobs=jobs,
            sdk_root=sdk_root,
            frozen=frozen,
            timeout_s=timeout_s,
        )
    )
    with timeout_budget(request.timeout_s) as callbacks, using_emitter(callbacks.protect(emit)):
        operations.build_app_impl(
            Path(request.app_dir).expanduser().resolve(),
            board=request.board,
            build_dir=Path(request.build_dir).expanduser().resolve() if request.build_dir else None,
            toolchain=request.toolchain,
            target=request.target,
            jobs=request.jobs,
            sdk_root=Path(request.sdk_root).expanduser().resolve() if request.sdk_root else None,
            frozen=request.frozen,
            on_line=callbacks.protect(on_line),
        )


@overload
def flash_app(
    app_dir: PathLike | AppFlashRequest[Literal[FlashRunner.JLINK]],
    *,
    board: str | None = None,
    build_dir: PathLike | None = None,
    toolchain: str | None = None,
    target: str | None = None,
    probe_serial: str | None = None,
    discover_probe: bool = False,
    runner: Literal[FlashRunner.JLINK] = FlashRunner.JLINK,
    probe_id: str | None = None,
    jobs: int = 8,
    sdk_root: PathLike | None = None,
    frozen: bool = False,
    timeout_s: float | None = None,
    emit: Emitter | None = None,
    on_line: Callable[[str], None] | None = None,
) -> FlashResult: ...


@overload
def flash_app(
    app_dir: PathLike | AppFlashRequest[_FlashRunnerT],
    *,
    board: str | None = None,
    build_dir: PathLike | None = None,
    toolchain: str | None = None,
    target: str | None = None,
    probe_serial: str | None = None,
    discover_probe: bool = False,
    runner: Literal[FlashRunner.PYOCD],
    probe_id: str | None = None,
    jobs: int = 8,
    sdk_root: PathLike | None = None,
    frozen: bool = False,
    timeout_s: float | None = None,
    emit: Emitter | None = None,
    on_line: Callable[[str], None] | None = None,
) -> PyOcdFlashResult: ...


@overload
def flash_app(
    app_dir: PathLike | AppFlashRequest[_FlashRunnerT],
    *,
    board: str | None = None,
    build_dir: PathLike | None = None,
    toolchain: str | None = None,
    target: str | None = None,
    probe_serial: str | None = None,
    discover_probe: bool = False,
    runner: FlashRunner = FlashRunner.JLINK,
    probe_id: str | None = None,
    jobs: int = 8,
    sdk_root: PathLike | None = None,
    frozen: bool = False,
    timeout_s: float | None = None,
    emit: Emitter | None = None,
    on_line: Callable[[str], None] | None = None,
) -> FlashResult | PyOcdFlashResult: ...


@request_arguments(AppFlashRequest)
def flash_app(
    app_dir: PathLike | AppFlashRequest[_FlashRunnerT],
    *,
    board: str | None = None,
    build_dir: PathLike | None = None,
    toolchain: str | None = None,
    target: str | None = None,
    probe_serial: str | None = None,
    discover_probe: bool = False,
    runner: FlashRunner = FlashRunner.JLINK,
    probe_id: str | None = None,
    jobs: int = 8,
    sdk_root: PathLike | None = None,
    frozen: bool = False,
    timeout_s: float | None = None,
    emit: Emitter | None = None,
    on_line: Callable[[str], None] | None = None,
) -> FlashResult | PyOcdFlashResult:
    """Build and flash an NSX app.

    *frozen* verifies locked inputs before configuration and build. *timeout_s*
    sets a separate wall-clock timeout for each subprocess. Without it, the pyOCD worker's
    limit grows with the number of erase sectors the image touches.

    The default J-Link runner uses the prepared CMake debug handoff.
    Set *probe_serial* for this call, omit it to use the configured preference
    or a single discovered probe, or set *discover_probe* to force discovery.

    With ``runner=FlashRunner.PYOCD``, NSX builds the registered GCC executable's
    flash image. Set *probe_id* to the exact ID from pyOCD inventory, or omit it
    when exactly one eligible probe is connected. The result reports the bytes
    verified, sectors programmed and reset outcome.
    """

    request = (
        app_dir
        if isinstance(app_dir, AppFlashRequest)
        else AppFlashRequest(
            app_dir=app_dir,
            board=board,
            build_dir=build_dir,
            toolchain=toolchain,
            target=target,
            probe_serial=probe_serial,
            discover_probe=discover_probe,
            runner=runner,
            probe_id=probe_id,
            jobs=jobs,
            sdk_root=sdk_root,
            frozen=frozen,
            timeout_s=timeout_s,
        )
    )
    with using_emitter(emit), timeout_budget(request.timeout_s):
        return operations.flash_app_impl(
            Path(request.app_dir).expanduser().resolve(),
            board=request.board,
            build_dir=Path(request.build_dir).expanduser().resolve() if request.build_dir else None,
            toolchain=request.toolchain,
            target=request.target,
            probe_serial=request.probe_serial,
            discover_probe=request.discover_probe,
            runner=request.runner,
            probe_id=request.probe_id,
            jobs=request.jobs,
            sdk_root=Path(request.sdk_root).expanduser().resolve() if request.sdk_root else None,
            frozen=request.frozen,
            on_line=on_line,
        )


def reset_target(
    *,
    device: str | None = None,
    app_dir: PathLike = ".",
    board: str | None = None,
    build_dir: PathLike | None = None,
    probe_serial: str | None = None,
    discover_probe: bool = False,
    kind: Literal["debug", "swpoi"] = "debug",
    interface: str = "SWD",
    speed_khz: int | None = None,
    timeout_s: float | None = None,
    verify_reconnect: bool = False,
    emit: Emitter | None = None,
) -> ResetResult:
    """Reset a configured app or an explicit J-Link device.

    With ``device`` supplied, app selectors are ignored and no app is needed.
    Otherwise resolve device and default speed from the selected app/board's
    prepared CMake context. Run :func:`configure_app` first; reset never configures, builds,
    or synchronizes modules. An explicit probe serial overrides the configured
    serial. Standalone resets default to 4000 kHz.

    ``swpoi`` writes ``0x1B`` to Ambiq RSTGEN at ``0x40000004``. The
    resulting target disconnect is accepted only when J-Link output contains
    the expected interrupted-write signature. ``verify_reconnect`` performs
    a separate bounded connection after either reset kind.
    """

    with using_emitter(emit), timeout_budget(timeout_s):
        return operations.reset_impl(
            app_dir=Path(app_dir),
            board=board,
            build_dir=Path(build_dir) if build_dir is not None else None,
            device=device,
            probe_serial=probe_serial,
            discover_probe=discover_probe,
            kind=kind,
            interface=interface,
            speed_khz=speed_khz,
            verify_reconnect=verify_reconnect,
        )


@request_arguments(AppViewRequest)
def view_app(
    app_dir: PathLike | AppViewRequest,
    *,
    board: str | None = None,
    build_dir: PathLike | None = None,
    toolchain: str | None = None,
    probe_serial: str | None = None,
    discover_probe: bool = False,
    sdk_root: PathLike | None = None,
    frozen: bool = False,
    reset_on_open: bool | None = None,
    reset_delay_ms: int = 400,
    duration_s: float | None = None,
    capture: PathLike | None = None,
    timeout_s: float | None = None,
    emit: Emitter | None = None,
) -> None:
    """Launch the SEGGER SWO viewer for an app.

    *frozen* verifies locked inputs before reconfiguration/preparation. Probe
    overrides and discovery are operation-local, as in :func:`flash_app`.
    The captured settings and reset recipe remain alive until viewer teardown.
    """

    request = (
        app_dir
        if isinstance(app_dir, AppViewRequest)
        else AppViewRequest(
            app_dir=app_dir,
            board=board,
            build_dir=build_dir,
            toolchain=toolchain,
            probe_serial=probe_serial,
            discover_probe=discover_probe,
            sdk_root=sdk_root,
            frozen=frozen,
            reset_on_open=reset_on_open,
            reset_delay_ms=reset_delay_ms,
            duration_s=duration_s,
            capture=capture,
            timeout_s=timeout_s,
        )
    )
    with using_emitter(emit), timeout_budget(request.timeout_s):
        operations.view_app_impl(
            Path(request.app_dir).expanduser().resolve(),
            board=request.board,
            build_dir=Path(request.build_dir).expanduser().resolve() if request.build_dir else None,
            toolchain=request.toolchain,
            probe_serial=request.probe_serial,
            discover_probe=request.discover_probe,
            sdk_root=Path(request.sdk_root).expanduser().resolve() if request.sdk_root else None,
            frozen=request.frozen,
            reset_on_open=request.reset_on_open,
            reset_delay_ms=request.reset_delay_ms,
            duration_s=request.duration_s,
            capture=Path(request.capture).expanduser().resolve() if request.capture else None,
        )


@request_arguments(AppCleanRequest)
def clean_app(
    app_dir: PathLike | AppCleanRequest,
    *,
    board: str | None = None,
    build_dir: PathLike | None = None,
    toolchain: str | None = None,
    full: bool = False,
    reset: bool = False,
    force: bool = False,
    timeout_s: float | None = None,
    emit: Emitter | None = None,
) -> None:
    """Clean or fully remove an app build directory.

    *timeout_s* sets a wall-clock budget for the underlying ``cmake``
    clean subprocess; the whole process group is killed on timeout.
    """

    request = (
        app_dir
        if isinstance(app_dir, AppCleanRequest)
        else AppCleanRequest(
            app_dir=app_dir,
            board=board,
            build_dir=build_dir,
            toolchain=toolchain,
            full=full,
            reset=reset,
            force=force,
            timeout_s=timeout_s,
        )
    )
    with using_emitter(emit), timeout_budget(request.timeout_s):
        operations.clean_app_impl(
            Path(request.app_dir).expanduser().resolve(),
            board=request.board,
            build_dir=Path(request.build_dir).expanduser().absolute()
            if request.build_dir
            else None,
            toolchain=request.toolchain,
            full=request.full,
            reset=request.reset,
            force=request.force,
        )
