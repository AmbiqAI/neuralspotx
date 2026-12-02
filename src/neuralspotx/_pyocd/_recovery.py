"""Persist complete sector images across a worker interruption on the same Linux host."""

import fcntl
import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from ._image import Image


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _state_dir() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or ".")
    if not state.is_absolute():
        state = Path.home() / ".local/state"
    if not state.is_absolute():
        raise ValueError("Flash recovery requires an absolute user state directory")
    root = state / "ambiq-pyocd-flash"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


@contextmanager
def _lock(name: str) -> Iterator[Path]:
    root = _state_dir()
    with (root / f"{name}.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield root / f"{name}.pending"


def probe_lock(uid: str):
    return _lock("probe-" + hashlib.sha256(uid.encode()).hexdigest())


def journal(chip_id: tuple[int, int]):
    return _lock("".join(f"{word:08x}" for word in chip_id))


def fingerprint(image: Image, bases: list[int], sector_size: int) -> bytes:
    h = hashlib.sha256(bytes.fromhex(image.policy_sha256))
    for value in (image.start, image.end, sector_size, len(bases), *bases):
        h.update(value.to_bytes(4, "big"))
    for address, data in image.spans:
        h.update(address.to_bytes(4, "big"))
        h.update(len(data).to_bytes(4, "big"))
        h.update(data)
    return h.digest()


def recover(path: Path, key: bytes, size: int) -> bytes | None:
    if not path.exists():
        return None
    with path.open("rb") as src:
        header = src.read(64)
        data = src.read(size + 1)
    if header[:32] != key:
        raise ValueError(
            f"{path} holds an interrupted flash of another image. Retry that image with the same "
            "probe to finish it and remove the file. If that image is gone, delete the file; "
            "the bytes it saved outside that image's spans are then lost"
        )
    if len(data) != size or header[32:] != hashlib.sha256(data).digest():
        raise ValueError(f"Damaged pending sector recovery file: {path}")
    return data


def save(path: Path, key: bytes, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(key + hashlib.sha256(data).digest() + data)
            out.flush()
            os.fsync(out.fileno())
            os.replace(temp, path)
            _sync_directory(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def complete(path: Path) -> None:
    if path.exists():
        path.unlink()
        _sync_directory(path.parent)
