# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.elf
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Parse an RV32 ELF into the flat (load-address, bytes) segments a loader writes.

This is deliberately thin: it turns an ELF file into a list of
:class:`Segment` records plus the entry point, and leaves the actual SBA
writes to :meth:`arvern_debug.target.Target.load_elf`. pyelftools is an
optional dependency (the ``[elf]`` extra); it is imported lazily so the base
install stays free of it.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import List

from .errors import ImageError


@dataclass(frozen=True)
class Segment:
    """One loadable chunk: ``data`` bytes to be written at ``paddr``."""

    paddr: int
    data: bytes


@dataclass(frozen=True)
class ElfImage:
    """A parsed ELF: entry point plus the segments to load."""

    entry: int
    segments: List[Segment]

    @property
    def total_bytes(self) -> int:
        return sum(len(s.data) for s in self.segments)


def parse_elf(source) -> ElfImage:
    """Parse ``source`` (a path or raw ``bytes``) into an :class:`ElfImage`.

    Only ``PT_LOAD`` segments are extracted, at their **physical** (load)
    address ``p_paddr`` -- for a linker script with LMA != VMA (e.g. ``.data``
    stored in flash/ROM and copied to RAM by crt0) the image lives at the load
    address, and crt0 relocates at run time. We load exactly ``p_filesz``
    bytes; the ``[p_filesz, p_memsz)`` tail is ``.bss`` and is the runtime's job
    to zero, NOT the loader's -- do not "fix" this by SBA-zeroing ``p_memsz``.
    Pure-bss segments (``p_filesz == 0``) are skipped entirely.
    """
    try:
        from elftools.elf.elffile import ELFFile
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise ImageError(
            "pyelftools is required for ELF loading; install it with "
            "`pip install '.[elf]'` in the arvern-tools checkout"
        ) from exc

    if isinstance(source, (bytes, bytearray)):
        stream = io.BytesIO(bytes(source))
    else:
        stream = open(source, "rb")

    try:
        try:
            elf = ELFFile(stream)
        except Exception as exc:  # pyelftools raises ELFError on a bad magic/header
            raise ImageError(f"not a valid ELF file: {exc}") from exc

        if elf.elfclass != 32:
            raise ImageError(f"expected a 32-bit ELF, got {elf.elfclass}-bit")
        if elf["e_machine"] != "EM_RISCV":
            raise ImageError(
                f"expected a RISC-V ELF, got e_machine={elf['e_machine']}"
            )

        segments: List[Segment] = []
        for seg in elf.iter_segments():
            if seg["p_type"] != "PT_LOAD":
                continue
            filesz = seg["p_filesz"]
            if filesz == 0:
                continue  # pure .bss -- crt0 zeroes it, the loader must not
            segments.append(
                Segment(paddr=seg["p_paddr"], data=bytes(seg.data()[:filesz]))
            )

        if not segments:
            raise ImageError("ELF has no loadable (PT_LOAD, non-bss) segments")

        return ElfImage(entry=elf["e_entry"], segments=segments)
    finally:
        stream.close()
