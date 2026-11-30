"""Typed request dataclasses for the programmatic NSX API."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Generic, Literal

if sys.version_info >= (3, 13):
    from typing import TypeVar
else:
    from typing_extensions import TypeVar

from ..constants import DEFAULT_BOARD
from ..models import FlashRunner

# ``ModuleInitRequest`` lives in the neutral ``models`` layer so the operations
# impl can consume it without importing ``api``. Re-exported here to preserve the
# public ``neuralspotx.api.ModuleInitRequest`` import path.
from ..models import ModuleInitRequest as ModuleInitRequest

PathLike = str | Path
_FlashRunnerT = TypeVar("_FlashRunnerT", bound=FlashRunner, default=Literal[FlashRunner.JLINK])


@dataclass(slots=True)
class AppCreateRequest:
    """Request parameters for creating a new NSX app.

    Attributes:
        app_dir: Target app root.
        board: Target board identifier.
        soc: Optional SoC override. When omitted, NSX infers it from ``board``.
        force: Allow writing into a non-empty app directory.
        no_bootstrap: Skip starter-module initialization.
        template: App template name (see ``operations.APP_TEMPLATES``).
    """

    app_dir: PathLike
    board: str = DEFAULT_BOARD
    soc: str | None = None
    force: bool = False
    no_bootstrap: bool = False
    template: str = "default"


@dataclass(slots=True)
class BoardCreateRequest:
    """Request parameters for scaffolding a custom board.

    Attributes:
        name: New custom board identifier (becomes ``boards/<name>/``).
        from_board: Parent EVB whose SoC/provider/CPU facts are inherited.
        app_dir: App root under which ``boards/<name>/`` is written.
        bsp_module: Explicit BSP provider module (defaults to nsx-bsp-<name>).
        force: Overwrite an existing ``boards/<name>/`` directory.
    """

    name: str
    from_board: str
    app_dir: PathLike = "."
    force: bool = False
    bsp_module: str | None = None


@dataclass(slots=True)
class AppActionRequest:
    """Base request for app-scoped actions.

    Attributes:
        app_dir: App directory containing ``nsx.yml``.
        board: Optional board override.
        build_dir: Optional build directory override.
        toolchain: Optional toolchain override (``gcc``, ``armclang``).
        sdk_root: Optional out-of-tree AmbiqSuite root passed through as
            ``-DNSX_AMBIQSUITE_ROOT_OVERRIDE=...`` during CMake configure.
        frozen: Before configure/build/debug preparation, verify ``modules/``
            against ``nsx.lock`` and raise instead of silently
            re-vendoring on any drift; modules missing from disk are
            fetched at their locked revision and verified. Mirrors
            ``AppSyncRequest.frozen``.
            Drift is rejected even in an already configured build, since Ninja
            may regenerate CMake inputs. No helper upgrade is implicit.
        timeout_s: Per-subprocess wall-clock budget (seconds).  ``None``
            disables the timeout.  When the budget elapses, the entire
            child process group is SIGTERM/SIGKILL'd and
            :class:`NSXError` is raised.

    ``frozen`` and ``timeout_s`` are keyword-only so subclasses (e.g.
    :class:`AppBuildRequest`) keep their existing positional argument
    order — inserting a new positional field into this base class would
    silently shift the meaning of positional construction like
    ``AppBuildRequest(app_dir, None, None, None, None, "all", 4)``.
    Construct with ``AppBuildRequest(app_dir, target="all", jobs=4,
    timeout_s=300)``.
    """

    app_dir: PathLike
    board: str | None = None
    build_dir: PathLike | None = None
    toolchain: str | None = None
    probe_serial: str | None = None
    sdk_root: PathLike | None = field(default=None, kw_only=True)
    frozen: bool = field(default=False, kw_only=True)
    timeout_s: float | None = field(default=None, kw_only=True)


@dataclass(slots=True)
class AppViewRequest(AppActionRequest):
    """Request parameters for launching the SWO viewer.

    Attributes:
        reset_on_open: When True, reset the target once the viewer
            attaches. When False, attach without resetting. When None
            (default), choose the board-appropriate policy.
        reset_delay_ms: Delay between attaching the viewer and issuing
            the reset, in milliseconds.
        duration_s: When set, terminate the viewer after this many
            seconds so the command always returns (instead of running
            until interrupted).
        capture: When set, line-stream the viewer's output to this file
            in addition to stdout.
    """

    reset_on_open: bool | None = None
    reset_delay_ms: int = 400
    duration_s: float | None = None
    capture: PathLike | None = None

    discover_probe: bool = field(default=False, kw_only=True)


@dataclass(slots=True)
class AppBuildRequest(AppActionRequest):
    """Request parameters for building an app."""

    target: str | None = None
    jobs: int = 8


@dataclass(slots=True)
class AppFlashRequest(AppActionRequest, Generic[_FlashRunnerT]):
    """Flash an app using the selected runner and its own probe selector."""

    runner: _FlashRunnerT | Literal[FlashRunner.JLINK] = field(
        default=FlashRunner.JLINK, kw_only=True
    )
    probe_id: str | None = field(default=None, kw_only=True)

    target: str | None = field(default=None, kw_only=True)
    jobs: int = 8

    discover_probe: bool = field(default=False, kw_only=True)


@dataclass(slots=True)
class AppCleanRequest(AppActionRequest):
    """Request parameters for cleaning an app build."""

    full: bool = False
    reset: bool = False
    force: bool = False


@dataclass(slots=True)
class AppLockRequest:
    """Request parameters for resolving and writing ``nsx.lock``.

    Attributes:
        app_dir: App directory containing ``nsx.yml``.
        update: Invalidate the resolve cache and reconsider prior resolutions.
        modules: Select Git projects through their module names with ``update=True``;
            alone this has no effect. Unrelated matching Git resolutions are
            preserved; new entries and changed sources/constraints still resolve.
        check: Do not write lock/build glue; fail on manifest/resolution drift.
            Matching prior branch SHAs may be reused, so this is not an
            upstream freshness check.
        quiet: Suppress the post-write summary print.
        timeout_s: Per-subprocess wall-clock budget (seconds).
        resolve_ttl_s: Override the resolve-ref cache TTL for this call.
            ``None`` uses the ``NSX_RESOLVE_TTL`` env var (default 300s).
            ``0`` disables caching.
    """

    app_dir: PathLike
    update: bool = False
    modules: list[str] | None = None
    check: bool = False
    quiet: bool = False
    timeout_s: float | None = None
    resolve_ttl_s: float | None = None


@dataclass(slots=True)
class AppSyncRequest:
    """Request parameters for materialising ``modules/`` from ``nsx.lock``.

    Attributes:
        app_dir: App directory containing ``nsx.lock``.
        frozen: Never modify a vendored tree — verify content hashes and
            fail on drift. Modules missing from disk are still fetched
            (over the network for git modules) at their locked revision
            and must match the lock exactly.
        force: Re-vendor every module even if content_hash matches.
        timeout_s: Per-subprocess wall-clock budget (seconds).  Applied
            to every individual ``git clone`` / ``git fetch`` invoked
            during the sync.
    """

    app_dir: PathLike
    frozen: bool = False
    force: bool = False
    timeout_s: float | None = None


@dataclass(slots=True)
class AppOutdatedRequest:
    """Request parameters for the ``nsx outdated`` report.

    Attributes:
        app_dir: App directory containing ``nsx.lock``.
        timeout_s: Per-subprocess wall-clock budget (seconds). Applied
            to each ``git ls-remote`` invoked while comparing locked
            commits to upstream tips. ``None`` disables the timeout.
    """

    app_dir: PathLike
    timeout_s: float | None = None


@dataclass(slots=True)
class AppUpdateRequest:
    """Request parameters for ``nsx update`` (lock --update + sync).

    Attributes:
        app_dir: App directory containing ``nsx.yml``.
        modules: Module names selecting projects to update; ``None`` or empty
            means all. Unrelated matching Git resolutions are preserved.
        timeout_s: Per-subprocess wall-clock budget (seconds).  Applied
            to every individual ``git`` subprocess invoked during the
            re-resolve and re-vendor phases.
    """

    app_dir: PathLike
    modules: list[str] | None = None
    timeout_s: float | None = None


@dataclass(slots=True)
class ModuleChangeRequest:
    """Request parameters for adding or removing a module."""

    app_dir: PathLike
    module: str
    dry_run: bool = False
    local: bool = False
    vendored: bool = False
    path: str | None = None
    boards: tuple[str, ...] = ()


@dataclass(slots=True)
class ModuleUpdateRequest:
    """Request parameters for updating one or more modules."""

    app_dir: PathLike
    module: str | None = None
    dry_run: bool = False


@dataclass(slots=True)
class ModuleRegisterRequest:
    """Request parameters for registering an app-local module override."""

    app_dir: PathLike
    module: str
    metadata: PathLike
    project: str
    project_url: str | None = None
    project_revision: str | None = None
    project_path: str | None = None
    project_local_path: PathLike | None = None
    override: bool = False
    dry_run: bool = False


@dataclass(slots=True)
class AppRttRequest:
    """Bounded, attach-only RTT channel 0 capture from a configured app.

    Timing values must be positive and finite. Duration starts when channel 0
    is ready. Startup includes dependency loading and probe selection. The
    runtime allows an additional three seconds for worker shutdown, followed
    by process termination if needed. No build, flash or reset is implicit.
    """

    app_dir: PathLike = "."
    board: str | None = None
    build_dir: PathLike | None = None
    target: str | None = None
    probe_serial: str | None = None
    duration_s: float = 10.0
    startup_timeout_s: float = 10.0
    capture: PathLike | None = None

    discover_probe: bool = field(default=False, kw_only=True)


@dataclass(slots=True)
class AppRunRequest:
    """Run a built Corstone ELF on the locally installed Arm FVP.

    The selected app and board must own the configured build directory.
    ``elf`` defaults to the app executable and is relative to that directory
    unless absolute. ``fvp`` is an explicit executable path; if omitted, use
    the board's model on PATH. The default model execution limit is 30 seconds.
    """

    app_dir: PathLike = "."
    board: str | None = None
    build_dir: PathLike | None = None
    elf: PathLike | None = None
    fvp: PathLike | None = None
    timeout_s: float = 30.0
