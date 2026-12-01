"""Simulated SWD probe with an Apollo4 Blue Plus KXR debug ROM, for real pyOCD sessions.

Any memory read in the CTI identification block that wedges the silicon (#394) is
recorded in ``Probe.wedged`` instead of hanging.
"""

from pyocd.core.memory_interface import MemoryInterface
from pyocd.probe.debug_probe import DebugProbe

CTI_ID_BLOCK = range(0xE0042FBC, 0xE0042FD0)
_ROM = 0xE00FF000
_CPUID = 0xE000ED00


def _component(base: int, cls: int, part: int, devtype: int = 0) -> dict[int, int]:
    """CIDR/PIDR (Arm JEP106 designer) plus DEVTYPE for a CoreSight-class component."""
    regs = {0xFD0: 0x04, 0xFE0: part & 0xFF, 0xFE4: 0xB0 | (part >> 8), 0xFE8: 0x0B}
    regs |= {0xFF0: 0x0D, 0xFF4: cls << 4, 0xFF8: 0x05, 0xFFC: 0xB1}
    if cls == 0x9:
        regs[0xFCC] = devtype
    return {base + offset: value for offset, value in regs.items()}


def _memory() -> dict[int, int]:
    memory = _component(_ROM, 0x1, 0x4C4)
    entries = (0xE000E000, 0xE0001000, 0xE0002000, 0xE0041000, 0xE0042000)
    for index, base in enumerate(entries):
        memory[_ROM + 4 * index] = ((base - _ROM) & 0xFFFFF000) | 0x3
    memory[_ROM + 4 * len(entries)] = 0
    memory |= _component(0xE000E000, 0xE, 0x00C)  # SCS
    memory |= _component(0xE0001000, 0xE, 0x002)  # DWT
    memory |= _component(0xE0002000, 0xE, 0x003)  # FPB
    memory |= _component(0xE0041000, 0x9, 0x925, devtype=0x13)  # ETM
    memory |= _component(0xE0042000, 0x9, 0x906, devtype=0x14)  # CTI
    memory[_CPUID] = 0x410FC241  # Cortex-M4 r0p1
    memory[0x40020000] = 0x08342050  # MCUCTRL CHIPPN on the measured KXR
    return memory


class Probe(DebugProbe):
    """Enough of an SWD probe for pyOCD attach, discovery and disconnect."""

    def __init__(self, *, accelerated: bool = False) -> None:
        super().__init__()
        self._is_open = False
        self._accelerated = accelerated
        self._memory = _memory()
        self._csw = 0
        self._tar = 0
        self._ctrl = 0
        self.wedged: list[int] = []

    description = vendor_name = product_name = unique_id = "simulated"

    @property
    def supported_wire_protocols(self):
        return [DebugProbe.Protocol.SWD]

    @property
    def wire_protocol(self):
        return DebugProbe.Protocol.SWD

    @property
    def is_open(self):
        return self._is_open

    @property
    def capabilities(self):
        return {DebugProbe.Capability.SWJ_SEQUENCE, DebugProbe.Capability.BANKED_DP_REGISTERS}

    def open(self):
        self._is_open = True

    def close(self):
        self._is_open = False

    def connect(self, protocol=None): ...
    def disconnect(self): ...
    def swj_sequence(self, length, bits): ...
    def set_clock(self, frequency): ...
    def reset(self): ...
    def assert_reset(self, asserted): ...
    def flush(self): ...

    def is_reset_asserted(self):
        return False

    def read(self, address: int) -> int:
        word = address & ~3
        if word in CTI_ID_BLOCK:
            self.wedged.append(word)
        return self._memory.get(word, 0)

    def read_dp(self, addr, now=True):
        value = {0x0: 0x2BA01477, 0x4: 0xF0000040 | (self._ctrl & 0x50000000)}.get(addr, 0)
        return value if now else (lambda: value)

    def write_dp(self, addr, data):
        if addr == 0x4:
            self._ctrl = data

    def read_ap(self, addr, now=True):
        value = 0
        if addr >> 24 == 0:  # AHB-AP 0
            value = {
                0xFC: 0x24770011,  # IDR
                0xF8: _ROM | 0x3,  # BASE
                0x00: self._csw | 0x00800040,
                0x04: self._tar,
            }.get(addr & 0xFC, 0)
            if addr & 0xFC == 0x0C:  # DRW
                value = self.read(self._tar)
                if self._csw & 0x30 == 0x10:
                    self._tar += 4
        return value if now else (lambda: value)

    def write_ap(self, addr, data):
        if addr >> 24 != 0:
            return
        if addr & 0xFC == 0x00:
            self._csw = data
        elif addr & 0xFC == 0x04:
            self._tar = data
        elif addr & 0xFC == 0x0C:
            self._memory[self._tar] = data
            if self._csw & 0x30 == 0x10:
                self._tar += 4

    def read_ap_multiple(self, addr, count=1, now=True):
        values = [self.read_ap(addr) for _ in range(count)]
        return values if now else (lambda: values)

    def write_ap_multiple(self, addr, values):
        for value in values:
            self.write_ap(addr, value)

    def get_memory_interface_for_ap(self, ap_address):
        # The J-Link probe accelerates MEM-AP access the same way.
        return _Accelerated(self) if self._accelerated else None


class _Accelerated(MemoryInterface):
    def __init__(self, probe: Probe) -> None:
        self._probe = probe

    def read_memory(self, addr, transfer_size=32, now=True, csw=None):
        value = self._probe.read(addr)
        return value if now else (lambda: value)

    def read_memory_block32(self, addr, size, csw=None):
        return [self._probe.read(addr + 4 * index) for index in range(size)]

    def write_memory(self, addr, data, transfer_size=32, csw=None): ...
    def write_memory_block32(self, addr, data, csw=None): ...
