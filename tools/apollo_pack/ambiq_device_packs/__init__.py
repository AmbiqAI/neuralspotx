"""Checked access to the Apollo DFP distributed in this optional wheel."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import as_file, files
from pathlib import Path


@dataclass(frozen=True)
class PackRelease:
    filename: str
    version: str
    size: int
    sha256: str

    @property
    def upstream_url(self) -> str:
        return f"https://download.ambiq.com/packs/{self.filename}"

    def verify(self, path: Path, expected_sha256: str) -> None:
        if expected_sha256 != self.sha256:
            raise ValueError("Consumer digest does not match this pack release")
        with path.open("rb") as source:
            if (
                path.stat().st_size != self.size
                or hashlib.file_digest(source, "sha256").hexdigest() != self.sha256
            ):
                raise ValueError(f"Pack size or SHA-256 mismatch for {self.filename}")


APOLLO_DFP = PackRelease(
    filename="AmbiqMicro.Apollo_DFP.1.6.0.pack",
    version="1.6.0",
    size=7_764_876,
    sha256="4af5ead00786b6416dff699ee62433abd7b09d12768db8735f3962abeae503f2",
)


@contextmanager
def verified_pack(*, expected_sha256: str) -> Iterator[Path]:
    """Yield the checked local archive for the duration of the context."""
    resource = files(__package__).joinpath(APOLLO_DFP.filename)
    with as_file(resource) as path:
        APOLLO_DFP.verify(path, expected_sha256)
        yield path.resolve()
