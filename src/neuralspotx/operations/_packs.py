# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, Ambiq
"""List and fetch intake-pinned CMSIS device packs, independently of probe drivers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import urlopen

from .._device_packs import PACKS
from .._errors import NSXConfigError


@dataclass(frozen=True)
class PackInfo:
    """An available device pack and whether a verified copy is cached locally."""

    name: str
    version: str
    filename: str
    url: str
    sha256: str
    cached: bool


def list_packs() -> tuple[PackInfo, ...]:
    """List NSX's pinned device packs without accessing the network."""
    result = []
    for pack in PACKS.values():
        try:
            pack.cached_bytes()
            cached = True
        except NSXConfigError:
            cached = False
        result.append(
            PackInfo(pack.name, pack.version, pack.filename, pack.upstream_url, pack.sha256, cached)
        )
    return tuple(result)


def fetch_pack(name: str, *, url: str | None = None, file: str | Path | None = None) -> Path:
    """Verify a vendor download, mirror URL or local archive and return its cached path."""
    if name not in PACKS:
        raise NSXConfigError(f"Unknown pack {name!r}. Run 'nsx pack list'.")
    if url is not None and file is not None:
        raise NSXConfigError("Choose one pack source: url or file.")
    pack = PACKS[name]
    location = url if url is not None else pack.upstream_url
    try:
        if file is None:
            parsed = urlsplit(location)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise NSXConfigError(
                    "Specify an HTTP(S) pack URL, or import an archive with --file."
                )
            with urlopen(location, timeout=30) as response:
                data = pack.verified_bytes(response)
        else:
            with Path(file).expanduser().open("rb") as stream:
                data = pack.verified_bytes(stream)
        dest = pack.cache_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=dest.parent) as staging:
            staged = Path(staging) / pack.filename
            staged.write_bytes(data)
            os.replace(staged, dest)
        return dest
    except (OSError, ValueError, HTTPException) as exc:
        raise NSXConfigError(f"Could not fetch {pack.filename}: {exc}") from exc
