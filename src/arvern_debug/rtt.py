"""Host side of the SEGGER RTT protocol.

RTT is a pair of ring buffers in target RAM plus a control block describing
them. The "protocol" is entirely host-driven: find the control block, read the
up-buffer, advance its read pointer. No target cooperation beyond the firmware
having linked SEGGER's code.

This module needs only ``read_word``/``write_word``/``read_mem``/``write_mem``
from whatever it is handed, so it works against a real :class:`~.target.Target`
or a stub in tests. It deliberately knows nothing about Qt.

**Why this works on aRVern while the hart runs:** every access here goes through
the Debug Module's System Bus Access, which arbitrates for the data AHB port.
On a halted-only SBA an RTT terminal would have to stop the core to read its
own console output, which defeats the point.

Note that OpenOCD cannot do this for a ``riscv`` target: it registers the
``rtt setup``/``start`` commands per target type and RISC-V is not among them
(0.12 registers them for ``cortex_m`` only). Hence a host-side implementation.

Control block layout, from ``SEGGER_RTT.h``::

    +0x00  acID[16]            "SEGGER RTT", written LAST by _DoInit()
    +0x10  MaxNumUpBuffers
    +0x14  MaxNumDownBuffers
    +0x18  aUp[0..MaxNumUpBuffers-1]      24 bytes each
     ...   aDown[0..MaxNumDownBuffers-1]  24 bytes each, immediately after

Each buffer descriptor::

    +0x00  sName          +0x0c  WrOff
    +0x04  pBuffer        +0x10  RdOff
    +0x08  SizeOfBuffer   +0x14  Flags

For an up-buffer the target advances ``WrOff`` and the host advances ``RdOff``;
for a down-buffer the roles swap. One byte is always left unused so that
``WrOff == RdOff`` unambiguously means empty rather than full.
"""
from __future__ import annotations

from .errors import ArvernDebugError

RTT_ID = b"SEGGER RTT"

# Control-block field offsets.
CB_ID_LEN = 16
CB_MAX_UP = 0x10
CB_MAX_DOWN = 0x14
CB_BUFFERS = 0x18

# Buffer-descriptor field offsets, and the stride between descriptors.
B_NAME, B_PTR, B_SIZE, B_WROFF, B_RDOFF, B_FLAGS = 0, 4, 8, 12, 16, 20
BUF_STRIDE = 24

# Default search window: the whole of this board's SRAM. Scanning ROM as well
# would risk latching onto a statically-initialised copy of the ID whose WrOff
# never moves.
DEFAULT_BASE = 0x8000_0000
DEFAULT_SIZE = 0x8000

# A sane ceiling for MaxNum*Buffers. Reading a half-initialised block yields
# garbage here, and without a bound we would try to describe 2^32 buffers.
MAX_BUFFERS = 16

MODE_NAMES = {0: "NO_BLOCK_SKIP", 1: "NO_BLOCK_TRIM", 2: "BLOCK_IF_FIFO_FULL"}


class RttBuffer:
    """One ring buffer: where its descriptor lives, and its geometry."""

    __slots__ = ("desc", "index", "ptr", "size", "flags", "name")

    def __init__(self, desc, index, ptr, size, flags, name=""):
        self.desc = desc        # address of the descriptor itself
        self.index = index
        self.ptr = ptr          # address of the ring buffer's data
        self.size = size
        self.flags = flags
        self.name = name

    @property
    def mode(self) -> str:
        return MODE_NAMES.get(self.flags & 3, str(self.flags & 3))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (f"<RttBuffer {self.index} {self.name!r} "
                f"0x{self.ptr:08x} {self.size}B {self.mode}>")


def find_control_block(target, addr=None, variables=None,
                       base=DEFAULT_BASE, size=DEFAULT_SIZE, log=None) -> int:
    """Locate the RTT control block.

    Three strategies, cheapest first: an explicit ``addr``; the ``_SEGGER_RTT``
    symbol from a :class:`~.symbols.VariableTable` built from the loaded ELF;
    then a bounded scan of ``base``/``size``.

    The symbol path is strongly preferred -- it is one lookup instead of up to
    32 KiB of bus reads, and it cannot mistake a stale copy for the real block.
    """
    def note(msg):
        if log:
            log(msg)

    if addr is not None:
        return addr

    if variables:
        for a, _size, name in variables.variables():
            if name == "_SEGGER_RTT":
                note(f"RTT: control block at 0x{a:08x} (_SEGGER_RTT symbol)")
                return a
        note("RTT: no _SEGGER_RTT symbol in the loaded ELF, scanning instead")

    note(f"RTT: scanning 0x{base:08x}+0x{size:x} for {RTT_ID.decode()!r} ...")
    step = 0x400
    overlap = len(RTT_ID) - 1      # so the ID cannot straddle two chunks unseen
    pos = base
    while pos < base + size:
        n = min(step + overlap, base + size - pos)
        idx = target.read_mem(pos, n).find(RTT_ID)
        if idx >= 0:
            note(f"RTT: control block at 0x{pos + idx:08x} (found by scan)")
            return pos + idx
        pos += step
    raise ArvernDebugError(
        f"no RTT control block in 0x{base:08x}+0x{size:x}. The firmware must "
        "have run far enough to initialise it -- SEGGER_RTT_Init() fills it in "
        "at runtime, so a freshly loaded but un-run image has nothing to find."
    )


class RttSession:
    """An attached RTT control block: its buffers, and the read/write pumps."""

    def __init__(self, target, cb: int, up, down):
        self.target = target
        self.cb = cb
        self.up = up
        self.down = down

    # -- attach ---------------------------------------------------------------
    @classmethod
    def attach(cls, target, addr=None, variables=None,
               base=DEFAULT_BASE, size=DEFAULT_SIZE, log=None) -> "RttSession":
        cb = find_control_block(target, addr=addr, variables=variables,
                                base=base, size=size, log=log)

        ident = target.read_mem(cb, CB_ID_LEN)
        if not ident.startswith(RTT_ID):
            # _DoInit() writes acID last, precisely so a host cannot observe a
            # half-built block. Seeing no ID is therefore either "not yet
            # initialised" or "wrong address" -- both worth retrying before
            # believing.
            raise ArvernDebugError(
                f"no RTT signature at 0x{cb:08x} (read {bytes(ident[:12])!r}). "
                "Either the firmware has not initialised RTT yet, or this is "
                "not the control block."
            )

        n_up = target.read_word(cb + CB_MAX_UP)
        n_down = target.read_word(cb + CB_MAX_DOWN)
        if not 0 < n_up <= MAX_BUFFERS or not 0 <= n_down <= MAX_BUFFERS:
            raise ArvernDebugError(
                f"implausible RTT buffer counts (up={n_up} down={n_down}) at "
                f"0x{cb:08x} -- the block is probably still being initialised."
            )

        def describe(index, slot):
            desc = cb + CB_BUFFERS + slot * BUF_STRIDE
            ptr = target.read_word(desc + B_PTR)
            sz = target.read_word(desc + B_SIZE)
            flags = target.read_word(desc + B_FLAGS)
            if sz and not 0 < sz <= 1 << 20:
                raise ArvernDebugError(
                    f"implausible RTT buffer size {sz} at 0x{desc:08x}")
            return RttBuffer(desc, index, ptr, sz, flags,
                             _read_name(target, desc))

        up = [describe(i, i) for i in range(n_up)]
        down = [describe(j, n_up + j) for j in range(n_down)]
        return cls(target, cb, up, down)

    # -- up: target -> host ---------------------------------------------------
    def read(self, channel: int = 0) -> bytes:
        """Drain everything pending on an up-channel.

        Advances ``RdOff`` afterwards, which is a **write to target memory** and
        is destructive: those bytes are gone, and a second reader (another GUI,
        or ``arvern-gdbserver --rtt-port``) polling the same block would steal
        them. Only one
        RTT consumer per target.

        The pointer is advanced only after the data is safely in hand, so a
        failure mid-read loses nothing.
        """
        buf = self._chan(self.up, channel, "up")
        if not buf.size:
            return b""
        wr = self.target.read_word(buf.desc + B_WROFF)
        rd = self.target.read_word(buf.desc + B_RDOFF)
        if wr == rd:
            return b""
        if wr >= buf.size or rd >= buf.size:
            raise ArvernDebugError(
                f"RTT up[{channel}] offsets out of range "
                f"(WrOff={wr} RdOff={rd} size={buf.size})")
        if wr > rd:
            data = self.target.read_mem(buf.ptr + rd, wr - rd)
        else:                                   # wrapped: tail first, then head
            data = (self.target.read_mem(buf.ptr + rd, buf.size - rd)
                    + self.target.read_mem(buf.ptr, wr))
        self.target.write_word(buf.desc + B_RDOFF, wr)
        return data

    def pending(self, channel: int = 0) -> int:
        """Bytes waiting on an up-channel, without consuming them."""
        buf = self._chan(self.up, channel, "up")
        if not buf.size:
            return 0
        wr = self.target.read_word(buf.desc + B_WROFF)
        rd = self.target.read_word(buf.desc + B_RDOFF)
        return (wr - rd) % buf.size

    # -- down: host -> target -------------------------------------------------
    def write(self, data: bytes, channel: int = 0) -> int:
        """Push bytes to a down-channel; returns how many were accepted.

        Short writes are normal and not an error: the ring holds ``size - 1``
        bytes at most, and if the firmware is not draining it, it fills. The
        caller decides whether to retry the remainder.
        """
        buf = self._chan(self.down, channel, "down")
        data = bytes(data)
        if not data or not buf.size:
            return 0
        wr = self.target.read_word(buf.desc + B_WROFF)
        rd = self.target.read_word(buf.desc + B_RDOFF)
        if wr >= buf.size or rd >= buf.size:
            raise ArvernDebugError(
                f"RTT down[{channel}] offsets out of range "
                f"(WrOff={wr} RdOff={rd} size={buf.size})")
        free = (rd - wr - 1) % buf.size     # -1: never let WrOff catch RdOff
        n = min(len(data), free)
        if n <= 0:
            return 0
        first = min(n, buf.size - wr)
        self.target.write_mem(buf.ptr + wr, data[:first])
        if n > first:
            self.target.write_mem(buf.ptr, data[first:n])
        # WrOff last: the target must never see a pointer covering bytes that
        # have not landed yet.
        self.target.write_word(buf.desc + B_WROFF, (wr + n) % buf.size)
        return n

    # -- misc -----------------------------------------------------------------
    def summary(self) -> str:
        """One-line-per-buffer description, for a log pane or --once probe."""
        out = [f"control block 0x{self.cb:08x}: "
               f"{len(self.up)} up, {len(self.down)} down"]
        for kind, bufs in (("up", self.up), ("down", self.down)):
            for b in bufs:
                label = f" {b.name!r}" if b.name else ""
                out.append(f"  {kind}[{b.index}]{label}: buffer 0x{b.ptr:08x}  "
                           f"{b.size} bytes  {b.mode}")
        return "\n".join(out)

    @staticmethod
    def _chan(bufs, channel, kind):
        if channel < 0 or channel >= len(bufs):
            raise ArvernDebugError(
                f"no RTT {kind}-channel {channel} (target has {len(bufs)})")
        return bufs[channel]


def _read_name(target, desc: int, limit: int = 32) -> str:
    """Best-effort read of a buffer's sName. Never fatal -- it is cosmetic."""
    try:
        ptr = target.read_word(desc + B_NAME)
        if not ptr:
            return ""
        raw = target.read_mem(ptr, limit)
        return raw.split(b"\0", 1)[0].decode("ascii", "replace")
    except Exception:       # noqa: BLE001 - a bad sName must not break attach
        return ""
