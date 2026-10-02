# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.disasm
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""RV32 (with compressed) disassembly via capstone.

Capstone is an optional dependency (the ``[disasm]`` extra): it is imported
lazily so the rest of the package works without it, and a missing install
raises :class:`DisasmUnavailable` with an actionable message.

:func:`disassemble` is resilient to bytes capstone cannot decode -- data mixed
into a code window, or an instruction from an extension capstone doesn't know --
emitting a ``.insn`` placeholder and continuing, so one bad halfword never
truncates the view.
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import ArvernDebugError


class DisasmUnavailable(ArvernDebugError):
    """capstone is not installed -- the ``[disasm]`` extra is required."""


@dataclass
class Insn:
    """One disassembled instruction."""

    addr: int
    size: int          # bytes (2 for compressed, 4 otherwise)
    data: bytes        # raw little-endian bytes
    mnemonic: str
    op_str: str

    @property
    def text(self) -> str:
        return f"{self.mnemonic} {self.op_str}".rstrip()


_MD = None  # cached capstone engine


def _engine():
    global _MD
    if _MD is None:
        try:
            from capstone import (
                CS_ARCH_RISCV,
                CS_MODE_RISCV32,
                CS_MODE_RISCVC,
                Cs,
            )
        except ImportError as exc:
            raise DisasmUnavailable(
                "disassembly needs capstone -- install the extra:\n"
                "    pip install '.[disasm]' in the arvern-tools checkout"
            ) from exc
        _MD = Cs(CS_ARCH_RISCV, CS_MODE_RISCV32 | CS_MODE_RISCVC)
    return _MD


def disassemble_elf(elf_path: str) -> list:
    """Disassemble every executable section of an ELF -> list[Insn] by vaddr.

    Reads the code straight from the ELF file (no target traffic), so the whole
    program can be shown and scrolled at once. Needs pyelftools (the ``[elf]``
    extra); raises :class:`~arvern_debug.errors.ImageError` if it is missing.
    """
    try:
        from elftools.elf.constants import SH_FLAGS
        from elftools.elf.elffile import ELFFile
    except ImportError as exc:  # pragma: no cover - covered by the [elf] extra
        from .errors import ImageError
        raise ImageError(
            "whole-program disassembly needs pyelftools -- "
            "pip install '.[elf]' in the arvern-tools checkout"
        ) from exc

    out: list[Insn] = []
    with open(elf_path, "rb") as fh:
        elf = ELFFile(fh)
        for sec in elf.iter_sections():
            if (sec["sh_type"] == "SHT_PROGBITS"
                    and sec["sh_flags"] & SH_FLAGS.SHF_EXECINSTR
                    and sec["sh_size"] > 0):
                out.extend(disassemble(sec.data(), sec["sh_addr"]))
    out.sort(key=lambda i: i.addr)
    return out


def disassemble(code: bytes, addr: int) -> list:
    """Disassemble RV32(+C) ``code`` starting at ``addr``; return a list of :class:`Insn`.

    Any byte capstone cannot decode becomes a 2-byte (or trailing 1-byte)
    ``.insn`` placeholder and decoding resumes past it -- the returned list
    always spans the whole input.
    """
    md = _engine()
    out: list[Insn] = []
    off, n = 0, len(code)
    while off < n:
        produced = False
        for insn in md.disasm(code[off:], addr + off):
            out.append(Insn(insn.address, insn.size, bytes(insn.bytes),
                            insn.mnemonic, insn.op_str))
            off += insn.size
            produced = True
        if not produced:  # capstone stalled on an undecodable halfword
            step = 2 if n - off >= 2 else 1
            raw = code[off:off + step]
            word = int.from_bytes(raw, "little")
            out.append(Insn(addr + off, step, raw, ".insn", f"0x{word:0{step * 2}x}"))
            off += step
    return out
