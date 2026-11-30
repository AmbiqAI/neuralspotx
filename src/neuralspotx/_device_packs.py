# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, Ambiq
"""Pinned device-pack releases shared by intake and hardware runners."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ._cache_paths import nsx_cache_root
from ._errors import NSXConfigError


@dataclass(frozen=True)
class PackRelease:
    name: str
    filename: str
    version: str
    size: int
    sha256: str
    upstream_url: str

    @property
    def cache_path(self) -> Path:
        return nsx_cache_root() / "packs" / self.sha256 / self.filename

    def verified_bytes(self, stream: BinaryIO) -> bytes:
        data = stream.read(self.size + 1)
        if len(data) != self.size or hashlib.sha256(data).hexdigest() != self.sha256:
            raise NSXConfigError(f"Pack size or SHA-256 mismatch for {self.filename}.")
        return data

    def cached_bytes(self) -> bytes:
        try:
            with self.cache_path.open("rb") as stream:
                return self.verified_bytes(stream)
        except (OSError, NSXConfigError) as exc:
            raise NSXConfigError(
                f"{exc} Run 'nsx pack fetch {self.name}' to cache a verified copy."
            ) from exc


APOLLO_DFP = PackRelease(
    name="apollo",
    filename="AmbiqMicro.Apollo_DFP.1.6.0.pack",
    version="1.6.0",
    size=7_764_876,
    sha256="4af5ead00786b6416dff699ee62433abd7b09d12768db8735f3962abeae503f2",
    upstream_url="https://download.ambiq.com/packs/AmbiqMicro.Apollo_DFP.1.6.0.pack",
)

PACKS = {APOLLO_DFP.name: APOLLO_DFP}
