# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.csr
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Control/Status Register catalogue and decoders for the GUI's CSR browser.

Pure data + pure functions (no I/O, no Qt) so they are trivially testable. The
GUI reads each :data:`CSRS` address over the DM abstract interface and renders
name / value / :func:`decode` -- a human summary for the registers where the bit
layout matters most (``mstatus``, ``mcause``, ``misa``).
"""

from __future__ import annotations

# CSRs shown in the browser, by section, in display order: (address, name).
# Rows the core does not implement are hidden after a read (abstract access to
# an absent CSR fails); PMP and Zihpm slots beyond the build's count read zero
# instead, so :func:`csr_in_build` trims them from ``marv_cfg``.
CSR_SECTIONS = (
    ("Machine trap", (
        (0x300, "mstatus"), (0x310, "mstatush"), (0x301, "misa"),
        (0x302, "medeleg"), (0x303, "mideleg"), (0x304, "mie"), (0x305, "mtvec"),
        (0x306, "mcounteren"), (0x320, "mcountinhibit"), (0x31A, "menvcfgh"),
        (0x340, "mscratch"), (0x341, "mepc"), (0x342, "mcause"), (0x343, "mtval"),
        (0x344, "mip"), (0x34B, "mtval2"),
    )),
    ("NMI & bus error", (
        (0x740, "mnscratch"), (0x741, "mnepc"), (0x742, "mncause"), (0x744, "mnstatus"),
        (0xFFC, "marv_epc"), (0xFFD, "marv_eaddr"), (0x7FE, "marv_estat"),
    )),
    ("aRVern", (
        (0x7FF, "marv_ctl"), (0x7FD, "marv_nmvec"), (0xFFE, "reset_vector"),
        (0xFFF, "marv_cfg"),
    )),
    ("Counters", (
        (0xB00, "mcycle"), (0xB80, "mcycleh"), (0xB02, "minstret"), (0xB82, "minstreth"),
        *(((0xB00 + n), f"mhpmcounter{n}") for n in range(3, 11)),
        *(((0xB80 + n), f"mhpmcounter{n}h") for n in range(3, 11)),
        *(((0x320 + n), f"mhpmevent{n}") for n in range(3, 11)),
    )),
    ("PMP", (
        (0x747, "mseccfg"),
        *(((0x3A0 + n), f"pmpcfg{n}") for n in range(4)),
        *(((0x3B0 + n), f"pmpaddr{n}") for n in range(16)),
    )),
    ("Triggers", (
        (0x7A0, "tselect"), (0x7A1, "tdata1"), (0x7A2, "tdata2"), (0x7A4, "tinfo"),
        (0x7A5, "tcontrol"),
    )),
    ("Debug", ((0x7B0, "dcsr"), (0x7B1, "dpc"))),
    ("Machine information", (
        (0xF11, "mvendorid"), (0xF12, "marchid"), (0xF13, "mimpid"), (0xF14, "mhartid"),
    )),
    ("Supervisor", (
        (0x100, "sstatus"), (0x104, "sie"), (0x105, "stvec"), (0x106, "scounteren"),
        (0x140, "sscratch"), (0x141, "sepc"), (0x142, "scause"), (0x143, "stval"),
        (0x144, "sip"), (0x180, "satp"),
    )),
)

# Flat catalogue (also the GDB ``org.gnu.gdb.riscv.csr`` feature).
CSRS = tuple(entry for _title, entries in CSR_SECTIONS for entry in entries)

# Read-only to the debugger (writes are ignored or trap); everything else may be
# written from the browser.
READ_ONLY_CSRS = frozenset({0x301, 0x742, 0x7A4, 0xF11, 0xF12, 0xF13, 0xF14,
                            0xFFC, 0xFFD, 0xFFE, 0xFFF})


def csr_in_build(addr: int, marv_cfg) -> bool:
    """False for a PMP or Zihpm slot that ``marv_cfg`` says this build lacks.

    Those slots read zero instead of failing, so a read alone cannot hide them.
    Every other CSR is judged by its read (``marv_cfg`` None = unknown = keep)."""
    if marv_cfg is None:
        return True
    pmp = {0: 0, 1: 4, 2: 8, 3: 16}[(marv_cfg >> 6) & 3]
    hpm = (marv_cfg >> 12) & 0xF
    if 0x3B0 <= addr <= 0x3BF:
        return addr - 0x3B0 < pmp
    if 0x3A0 <= addr <= 0x3A3:
        return (addr - 0x3A0) * 4 < pmp
    for base in (0xB00, 0xB80, 0x320):
        if base + 3 <= addr <= base + 10:
            return addr - base - 3 < hpm
    return True


_EXCEPTIONS = {
    0: "instruction address misaligned", 1: "instruction access fault",
    2: "illegal instruction", 3: "breakpoint", 4: "load address misaligned",
    5: "load access fault", 6: "store/AMO address misaligned",
    7: "store/AMO access fault", 8: "ecall from U", 9: "ecall from S",
    11: "ecall from M", 12: "instruction page fault", 13: "load page fault",
    15: "store/AMO page fault", 16: "double trap",
}
_INTERRUPTS = {
    1: "supervisor software", 3: "machine software", 5: "supervisor timer",
    7: "machine timer", 9: "supervisor external", 11: "machine external",
}
_PRIV = {0: "U", 1: "S", 3: "M"}


def decode_mcause(value: int) -> str:
    """``mcause``/``scause`` -> ``interrupt: ...`` / ``exception: ...``."""
    code = value & 0x7FFFFFFF
    if value & (1 << 31):
        return f"interrupt: {_INTERRUPTS.get(code, f'code {code}')}"
    return f"exception: {_EXCEPTIONS.get(code, f'code {code}')}"


def decode_mstatus(value: int) -> str:
    """``mstatus`` -> the key interrupt-enable / previous-privilege fields."""
    return (
        f"MIE={(value >> 3) & 1} MPIE={(value >> 7) & 1} "
        f"MPP={_PRIV.get((value >> 11) & 3, '?')} "
        f"SIE={(value >> 1) & 1} SPIE={(value >> 5) & 1} "
        f"SPP={'S' if (value >> 8) & 1 else 'U'}"
    )


def decode_misa(value: int) -> str:
    """``misa`` -> e.g. ``RV32IMAC`` (base width + present extension letters)."""
    if value == 0:
        return ""
    width = {1: "RV32", 2: "RV64", 3: "RV128"}.get((value >> 30) & 3, "RV?")
    exts = "".join(chr(ord("A") + i) for i in range(26) if value & (1 << i))
    return f"{width}{exts}"


# misa extension-letter -> meaning (bits 0..25; base I/E handled separately).
_MISA_EXT = {
    "A": "atomics", "B": "bit-manip", "C": "compressed", "D": "double-float",
    "F": "single-float", "H": "hypervisor", "M": "mul/div", "N": "user-irq",
    "P": "packed-SIMD", "Q": "quad-float", "S": "supervisor", "U": "user",
    "V": "vector",
}

# aRVern marv_cfg[19:18] / [17:16] multiplier / divider type encodings.
_MUL_TYPE = {0: "none", 1: "single-cycle", 2: "4-cycle", 3: "16-cycle"}
_DIV_TYPE = {0: "none", 1: "radix-8 (12 cyc)", 2: "radix-4 (17 cyc)", 3: "radix-2 (33 cyc)"}


def misa_fields(value):
    """``misa`` -> list of ``(label, text)`` for a verbose display."""
    if value is None:
        return [("misa", "n/a")]
    mxl = (value >> 30) & 3
    out = [("Base width (MXL)",
            {1: "RV32 (32-bit)", 2: "RV64 (64-bit)", 3: "RV128 (128-bit)"}.get(mxl, "?"))]
    if value & (1 << 4):        # E (bit 4)
        out.append(("Base ISA", "E  (RV32E, 16 registers)"))
    elif value & (1 << 8):      # I (bit 8)
        out.append(("Base ISA", "I  (RV32I, 32 registers)"))
    exts = []
    for i in range(26):
        letter = chr(ord("A") + i)
        if value & (1 << i) and letter not in ("E", "I"):
            exts.append(f"{letter} ({_MISA_EXT.get(letter, 'reserved')})")
    out.append(("Extensions", ", ".join(exts) if exts else "(none)"))
    return out


def mimpid_fields(value):
    """aRVern ``mimpid`` -> list of ``(label, text)``.

    ``mimpid`` is a pure implementation-version register: ``{major, minor, patch}``,
    one byte each, with ``[7:0]`` reserved. The build configuration it used to carry
    lives in ``marv_cfg`` (0xFFF) -- see :func:`marv_cfg_fields`.
    """
    if value is None:
        return [("mimpid", "n/a")]

    major = (value >> 24) & 0xFF
    minor = (value >> 16) & 0xFF
    patch = (value >> 8) & 0xFF
    return [("RTL version", f"v{major}.{minor}.{patch}")]


_C_LEVEL = {0: "none", 1: "Zca", 2: "Zca+Zcb", 3: "Zca+Zcb+Zcmp",
            4: "Zca+Zcb+Zcmp+Zcmt"}
_B_LEVEL = {0: "none", 1: "Zbb", 2: "Zbb+Zba", 3: "Zbb+Zba+Zbs",
            4: "Zbb+Zba+Zbs+Zbc"}
_PMP_NR  = {0: "none", 1: "4 entries + Smepmp", 2: "8 entries + Smepmp", 3: "16 entries + Smepmp"}


def marv_cfg_fields(value):
    """aRVern ``marv_cfg`` (0xFFF) -> list of ``(label, text)``.

    Build-configuration discovery word. One semantic owner per nibble, so the raw
    hex is readable: digit 7 = system flags, 6 = C level, 5 = B level, 4 = mul/div,
    3 = HPM count, 2 = trigger count, 1 = PMP + microarch, 0 = presence flags.

    Meaningful only when ``marchid`` identifies the core as aRVern: a core without
    the register reads 0, which is also a legal value for a minimal build.
    """
    if value is None:
        return [("marv_cfg", "n/a")]

    def bit(n):
        return (value >> n) & 1

    def fld(hi, lo):
        return (value >> lo) & ((1 << (hi - lo + 1)) - 1)

    def yn(b):
        return "yes" if b else "no"

    return [
        ("C extension",    _C_LEVEL.get(fld(26, 24), "?")),
        ("B extension",    _B_LEVEL.get(fld(22, 20), "?")),
        ("Multiplier",     _MUL_TYPE.get(fld(19, 18), "?")),
        ("Divider",        _DIV_TYPE.get(fld(17, 16), "?")),
        ("Zihpm counters", str(fld(15, 12))),
        ("Sdtrig triggers", str(fld(11, 8))),
        ("PMP",            _PMP_NR[fld(7, 6)]),
        ("Single Cycle Branch", "True" if bit(5) else "False"),
        ("Reset",          "asynchronous" if bit(4) else "synchronous"),
        ("Zicntr",         yn(bit(3))),
        ("S+U modes",      yn(bit(2))),
        ("External debug", yn(bit(1))),
        ("Custom CSR",     yn(bit(0))),
        ("Cache sideband", yn(bit(28))),
    ]


# Arvern Silicon identity. JEDEC JEP106 bank 18 (17 continuation codes), ID 0x7B:
# mvendorid = (17 << 7) | 0x7B; a JTAG IDCODE manufacturer field [11:1] carries the
# continuation count modulo 16 instead, (1 << 7) | 0x7B. marchid 54 is aRVern's
# RISC-V International open-source architecture ID.
ARVERN_MVENDORID = 0x000008FB
ARVERN_MARCHID = 0x00000036
ARVERN_IDCODE_MFG = 0x0FB


def id_text(name: str, value) -> str:
    """``mvendorid`` / ``marchid`` / JTAG ``idcode`` as hex, named when it is ours."""
    if value is None:
        return "n/a"
    known = {"mvendorid": value == ARVERN_MVENDORID,
             "marchid": value == ARVERN_MARCHID,
             "idcode": (value >> 1) & 0x7FF == ARVERN_IDCODE_MFG and value & 1}
    label = {"mvendorid": "Arvern Silicon", "marchid": "aRVern",
             "idcode": "Arvern Silicon"}[name]
    return f"0x{value:08x}" + (f" ({label})" if known[name] else "")


def _flags(value: int, names) -> str:
    """Names of the set bits, ``names`` = ``((bit, name), ...)``; ``-`` if none."""
    on = [name for bit, name in names if (value >> bit) & 1]
    return " ".join(on) if on else "-"


_IRQ_BITS = ((1, "SSI"), (3, "MSI"), (5, "STI"), (7, "MTI"), (9, "SEI"), (11, "MEI"))
_CNT_BITS = ((0, "CY"), (1, "TM"), (2, "IR")) + tuple((n, f"HPM{n}") for n in range(3, 11))
_DCSR_CAUSE = {1: "ebreak", 2: "trigger", 3: "haltreq", 4: "step",
               5: "resethaltreq", 6: "halt group", 7: "other"}
_PMP_A = {0: "OFF", 1: "TOR", 2: "NA4", 3: "NAPOT"}


def decode_irq_bits(value: int) -> str:
    """``mie``/``mip``/``sie``/``sip`` -> set standard bits + platform IRQs 16..31."""
    out = _flags(value, _IRQ_BITS)
    plat = [str(n - 16) for n in range(16, 32) if (value >> n) & 1]
    if plat:
        out = ("" if out == "-" else out + " ") + "platform " + ",".join(plat)
    return out


def decode_mncause(value: int) -> str:
    """``mncause`` -> RNMI source, or the cause a Smdbltrp double trap diverted."""
    if value & (1 << 31):
        return {2: "RNMI: nmi pin", 3: "RNMI: data-bus error"}.get(
            value & 0x7FFFFFFF, f"RNMI: code {value & 0x7FFFFFFF}")
    if value == 0:
        return ""
    return f"double trap: {_EXCEPTIONS.get(value & 0x1F, f'code {value & 0x1F}')}"


def decode_dcsr(value: int) -> str:
    """``dcsr`` -> halt cause, privilege and the enabled debug controls."""
    cause = _DCSR_CAUSE.get((value >> 6) & 7, "-")
    return (f"cause={cause} prv={_PRIV.get(value & 3, '?')} "
            + _flags(value, ((15, "ebreakm"), (13, "ebreaks"), (12, "ebreaku"),
                             (11, "stepie"), (10, "stopcount"), (9, "stoptime"),
                             (4, "mprven"), (3, "nmip"), (2, "step"))))


def decode_pmpcfg(value: int) -> str:
    """``pmpcfgN`` -> one ``L A XWR`` group per entry byte."""
    parts = []
    for i in range(4):
        b = (value >> (8 * i)) & 0xFF
        perm = "".join(c if (b >> bit) & 1 else "-" for bit, c in ((0, "R"), (1, "W"), (2, "X")))
        parts.append(f"{_PMP_A[(b >> 3) & 3]}:{perm}{'L' if b & 0x80 else ''}")
    return " ".join(parts)


def decode_tdata1(value: int) -> str:
    """``tdata1`` -> trigger type; for ``mcontrol6`` the match kind and modes."""
    ttype = value >> 28
    if ttype == 0:
        return "no trigger"
    if ttype != 6:
        return f"type {ttype}"
    kind = "".join(c for bit, c in ((2, "X"), (1, "W"), (0, "R")) if (value >> bit) & 1)
    action = {0: "breakpoint exception", 1: "enter debug"}.get((value >> 12) & 0xF, "?")
    modes = "".join(c for bit, c in ((6, "M"), (4, "S"), (3, "U")) if (value >> bit) & 1)
    hit = " hit" if (value >> 22) & 1 else ""
    return f"mcontrol6 {kind or '-'} {modes or '-'} -> {action}{hit}"


def decode(addr: int, value) -> str:
    """Human-readable decode for the CSRs whose bit layout is worth showing."""
    if value is None:
        return ""
    if addr == 0x300:
        return decode_mstatus(value)
    if addr == 0x100:
        return (f"SIE={(value >> 1) & 1} SPIE={(value >> 5) & 1} "
                f"SPP={'S' if (value >> 8) & 1 else 'U'} SDT={(value >> 24) & 1}")
    if addr in (0x342, 0x142):
        if value == 0:                       # the reset value: usually no trap yet
            return "0: no trap since reset (or instruction address misaligned)"
        return decode_mcause(value)
    if addr == 0x301:
        return decode_misa(value)
    if addr == 0x310:
        return f"MDT={(value >> 10) & 1}"
    if addr == 0x31A:
        return f"DTE={(value >> 27) & 1}"
    if addr in (0x305, 0x105):
        return {0: "direct", 1: "vectored"}.get(value & 3, "?")
    if addr in (0x304, 0x344, 0x104, 0x144, 0x303):
        return decode_irq_bits(value)
    if addr == 0x302:
        return ", ".join(_EXCEPTIONS.get(n, str(n)) for n in range(32) if (value >> n) & 1)
    if addr in (0x306, 0x320, 0x106):
        return _flags(value, _CNT_BITS)
    if addr == 0x34B:
        return _EXCEPTIONS.get(value, f"code {value}") if value else ""
    if addr == 0x742:
        return decode_mncause(value)
    if addr == 0x744:
        return f"NMIE={(value >> 3) & 1} MNPP={_PRIV.get((value >> 11) & 3, '?')}"
    if addr == 0x7FE:
        return _flags(value, ((0, "valid"), (2, "overrun"), (1, "store"),
                              (4, "uop"), (3, "restartable")))
    if addr == 0x7FF:
        return _flags(value, ((0, "irqkill_muldiv"), (1, "irqkill_uop"),
                              (2, "livelock_prot"), (3, "wfi_clkgate_dis")))
    if addr == 0xFFF:
        return ", ".join(f"{k} {v}" for k, v in marv_cfg_fields(value)
                         if k in ("C extension", "B extension", "PMP"))
    if 0x3A0 <= addr <= 0x3A3:
        return decode_pmpcfg(value)
    if addr == 0x747:
        return _flags(value, ((0, "MML"), (1, "MMWP"), (2, "RLB")))
    if addr == 0x7A1:
        return decode_tdata1(value)
    if addr == 0x7A5:
        return f"MTE={(value >> 3) & 1} MPTE={(value >> 7) & 1}"
    if addr == 0x7B0:
        return decode_dcsr(value)
    if addr == 0xF11 and value == ARVERN_MVENDORID:
        return "Arvern Silicon"
    if addr == 0xF12 and value == ARVERN_MARCHID:
        return "aRVern"
    if addr == 0xF13 and value:
        return mimpid_fields(value)[0][1]
    return ""
