"""Typed internal models for NSX registry, manifest, and app metadata.

This module is a thin facade: every name below is re-exported from a
sibling submodule under :mod:`neuralspotx.models`. Importers using the
historic ``from neuralspotx.models import X`` path continue to work
unchanged. New code may import from the leaf submodules directly.
"""

from __future__ import annotations

from ._cache import CacheCleanResult, CacheEntry, CacheInfo
from ._changes import ModuleChange
from ._command import (
    CommandCategory,
    CommandHint,
    CommandScope,
    DoctorCheck,
    DoctorReport,
)
from ._console import ConsoleConfig
from ._discovery import DiscoveryRecord, SearchMatch, SearchResult
from ._hardware import FlashResult, FlashRunner, PyOcdFlashResult, ResetResult
from ._loader import NsxProject
from ._module_dependency import ModuleDependency
from ._module_metadata import ModuleMetadata
from ._outdated import OutdatedModule, OutdatedReport, OutdatedSkip
from ._project import (
    AppConfig,
    AppModule,
    ModuleEntry,
    ModuleRegistryOverride,
    ModuleSource,
    ProjectEntry,
    ResolvedTarget,
)
from ._requests import ModuleInitRequest
from ._rtt import RttResult, RttSettings
from ._run import RunResult

__all__ = [
    "RunResult",
    "ConsoleConfig",
    "RttResult",
    "RttSettings",
    "AppConfig",
    "AppModule",
    "ResolvedTarget",
    "CacheCleanResult",
    "CacheEntry",
    "CacheInfo",
    "CommandCategory",
    "CommandHint",
    "CommandScope",
    "DiscoveryRecord",
    "DoctorCheck",
    "DoctorReport",
    "FlashResult",
    "FlashRunner",
    "PyOcdFlashResult",
    "ModuleChange",
    "ModuleEntry",
    "ModuleInitRequest",
    "ModuleMetadata",
    "ModuleDependency",
    "ModuleRegistryOverride",
    "ModuleSource",
    "NsxProject",
    "OutdatedModule",
    "OutdatedReport",
    "OutdatedSkip",
    "ProjectEntry",
    "ResetResult",
    "SearchMatch",
    "SearchResult",
]
