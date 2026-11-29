"""Checked access to the Apollo DFP distributed in this optional wheel."""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory


@dataclass(frozen=True)
class PackRelease:
    filename: str
    version: str
    size: int
    sha256: str
    notice_examples: tuple[str, ...]
    redistribution_status: str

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
    notice_examples=("Device/Include/apollo3p.h", "Device/Include/apollo1.h"),
    redistribution_status="pending review of archive-wide permissions and required notices",
)


@contextmanager
def verified_pack(*, expected_sha256: str) -> Iterator[Path]:
    """Yield the checked local archive for the duration of the context."""
    resource = files(__package__).joinpath(APOLLO_DFP.filename)
    with TemporaryDirectory() as directory:
        path = Path(directory).resolve() / APOLLO_DFP.filename
        with resource.open("rb") as source, path.open("xb") as destination:
            shutil.copyfileobj(source, destination)
        APOLLO_DFP.verify(path, expected_sha256)
        yield path
