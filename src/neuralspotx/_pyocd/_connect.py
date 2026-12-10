"""Connect-time SoC profiles applied through pyOCD's session delegate.

pyOCD identifies debug components by reading the identification registers of every
ROM table entry. On Apollo4 Blue Plus KXR, one of those reads never completes, and the
debug port stays wedged until power is removed (#394). This is a workaround for that
SoC integration defect, not a pyOCD fix.

The delegate guards exact address ranges only while pyOCD discovers components, the
step that reads identification registers; nothing later addresses them. It patches no
pyOCD class. ADIv6 root components are not covered; Apollo parts use ADIv5.

Profiles are keyed by exact part number. The runner attaches with the profile its SoC
policy's parts share, before it reads the chip; a SoC without hardware evidence has no
policy, and the runner refuses it.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, cast

from ._compat import BENCH_QUALIFIED_PYOCD


@dataclass(frozen=True, slots=True)
class GuardedRange:
    """Word-aligned interval ``[start, end)`` that discovery reads as zero."""

    start: int
    end: int
    reason: str

    def __post_init__(self) -> None:
        if self.start % 4 or self.end % 4 or not self.start < self.end:
            raise ValueError("Guarded discovery ranges must be word-aligned and non-empty")

    def __contains__(self, address: int) -> bool:
        return self.start <= address < self.end


@dataclass(frozen=True, slots=True)
class ConnectProfile:
    family: str
    discovery_guards: tuple[GuardedRange, ...] = ()
    # Opens tried while pyOCD reports "Target not detected", RETRY_SECONDS apart.
    connect_attempts: int = 1
    # Generic J-Link device for pyOCD's J-Link block memory path (#399); None keeps the
    # per-word CoreSight path. A generic core name runs no vendor J-Link script.
    jlink_device: str | None = None


APOLLO3 = ConnectProfile("apollo3", jlink_device="Cortex-M4")
APOLLO4 = ConnectProfile(
    "apollo4",
    (
        GuardedRange(
            0xE0042FBC,
            0xE0042FD0,
            "CTI DEVARCH..DEVTYPE: the read never completes and wedges the debug port (#394)",
        ),
    ),
    # J-Link's connect reads the CTI only at CID/PID (0xE0042FE0), outside the guard.
    jlink_device="Cortex-M4",
)

# After an image the secure bootloader rejects has been flashed twice, the next attach
# can report "Target not detected" for up to about 4 s (#387).
# No J-Link device: pyOCD offers the block path only for ADIv5 AP 0, and the Apollo510
# debug port is ADIv6; J-Link's own connect also fell back to connect-under-reset there.
APOLLO5 = ConnectProfile("apollo5", connect_attempts=4)
RETRY_SECONDS = 2.0
NOT_DETECTED = "Target not detected"

# Add a part only with attach evidence from that part (#387).
_PROFILES: Mapping[str, ConnectProfile] = {
    "AMA3B2KK-KBR": APOLLO3,  # Apollo3 Blue Plus KBR
    "AMA4B2KL-KXR": APOLLO4,  # Apollo4 Blue Lite KXR
    "AMA4B2KP-KXR": APOLLO4,  # Apollo4 Blue Plus KXR
    "AMAP42KP-KBR": APOLLO4,  # Apollo4 Plus
    "AP330MPA-CBR": APOLLO5,  # Apollo330P
    "AP510BFA-CBR": APOLLO5,  # Apollo510B
    "AP510DLA-CBR": APOLLO5,  # Apollo510 Lite
    "AP510NFA-CBR": APOLLO5,  # Apollo510
}


def connect_profile(part: str) -> ConnectProfile:
    try:
        return _PROFILES[part]
    except KeyError:
        raise ValueError(
            f"No pyOCD connect profile for part {part}; it has not been qualified for attach"
        ) from None


class _MemoryAP(Protocol):
    read_memory_block32: Callable[[int, int], Sequence[int]]
    read_memory: Callable[..., object]


class _Target(Protocol):
    @property
    def aps(self) -> Mapping[object, object]: ...


class _Sequence(Protocol):
    def has_task(self, name: str) -> bool: ...
    def get_task(self, name: str) -> Callable[[], object]: ...
    def wrap_task(self, name: str, wrapper: Callable[[object], object]) -> object: ...
    def replace_task(self, name: str, replacement: Callable[[], object]) -> object: ...


def _require(sequence: object, name: str) -> _Sequence:
    has_task = getattr(sequence, "has_task", None)
    if not callable(has_task) or not has_task(name):
        raise RuntimeError(
            f"pyOCD no longer provides the {name!r} init task, so the connect guard for "
            "this SoC cannot be applied; refusing to attach"
        )
    return cast(_Sequence, sequence)


class ConnectDelegate:
    """Session delegate; pyOCD calls ``will_init_target`` before target discovery."""

    def __init__(self, profile: ConnectProfile) -> None:
        self.profile = profile
        self.guarded_words = 0
        self.applied = False

    def confirm_applied(self) -> None:
        """Fail if pyOCD connected without running the guarded discovery."""
        if self.profile.discovery_guards and not self.applied:
            raise RuntimeError(
                f"pyOCD connected without the {self.profile.family} discovery guard; "
                "power-cycle the board if it no longer responds, then install "
                f"pyocd=={BENCH_QUALIFIED_PYOCD}"
            )

    def will_init_target(self, target: _Target, init_sequence: object) -> None:
        if not self.profile.discovery_guards:
            return
        _require(init_sequence, "discovery").wrap_task(
            "discovery", lambda discovery: self._guard_discovery(target, discovery)
        )

    def _guard_discovery(self, target: _Target, discovery: object) -> object:
        sequence = _require(discovery, "find_components")
        find_components = sequence.get_task("find_components")

        def guarded() -> None:
            aps = _memory_aps(target.aps.values())
            if not aps:
                raise RuntimeError(
                    f"pyOCD found no memory access port to guard for {self.profile.family}; "
                    "refusing to attach"
                )
            restore = [self._install(ap) for ap in aps]
            self.applied = True
            try:
                # find_components returns the per-AP sequence; run it while guarded.
                per_ap = find_components()
                invoke = getattr(per_ap, "invoke", None)
                if callable(invoke):
                    invoke()
            finally:
                for undo in reversed(restore):
                    undo()

        sequence.replace_task("find_components", guarded)
        return sequence

    def _guarded(self, address: int) -> bool:
        return any(address in guard for guard in self.profile.discovery_guards)

    def _touches_guard(self, address: int, size_bytes: int) -> bool:
        first = address - address % 4
        return any(self._guarded(word) for word in range(first, address + size_bytes, 4))

    def _install(self, ap: _MemoryAP) -> Callable[[], None]:
        # pyOCD binds these per instance, so restore the exact callables afterwards.
        block, single = ap.read_memory_block32, ap.read_memory

        def read_block(address: int, size: int) -> Sequence[int]:
            words: list[int] = []
            index = 0
            while index < size:
                if self._guarded(address + 4 * index):
                    words.append(0)
                    self.guarded_words += 1
                    index += 1
                    continue
                stop = index
                while stop < size and not self._guarded(address + 4 * stop):
                    stop += 1
                words.extend(block(address + 4 * index, stop - index))
                index = stop
            return words

        def read_single(address: int, transfer_size: int = 32, now: bool = True) -> object:
            if self._touches_guard(address, max(transfer_size // 8, 1)):
                self.guarded_words += 1
                return 0 if now else (lambda: 0)
            return single(address, transfer_size, now)

        ap.read_memory_block32 = read_block
        ap.read_memory = read_single

        def undo() -> None:
            ap.read_memory_block32 = block
            ap.read_memory = single

        return undo


def _memory_aps(aps: Iterable[object]) -> list[_MemoryAP]:
    return [
        cast(_MemoryAP, ap)
        for ap in aps
        if callable(getattr(ap, "read_memory_block32", None))
        and callable(getattr(ap, "read_memory", None))
    ]
