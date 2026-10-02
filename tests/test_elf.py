# SPDX-License-Identifier: BSD-3-Clause
"""ELF loader tests: parse an RV32 image and SBA-load it into the mock DTM.

The ELF fixtures are hand-built byte-for-byte (no riscv-gcc / no checked-in
blob), so the test is self-contained and documents the exact ELF32 layout the
loader relies on.
"""

import struct

import pytest

from arvern_debug.elf import parse_elf
from arvern_debug.errors import ImageError
from arvern_debug.target import Target

EM_RISCV = 243
PT_LOAD = 1

ELF32_EHDR = "<16sHHIIIIIHHHHHH"   # 52 bytes
ELF32_PHDR = "<IIIIIIII"           # 32 bytes


def build_elf32(segments, entry=0x20000000, machine=EM_RISCV, elfclass=1):
    """Assemble a little-endian ELF32 with the given PT_LOAD segments.

    ``segments`` is a list of (paddr, data, memsz) -- memsz > len(data) leaves a
    .bss tail (p_filesz < p_memsz). vaddr is set equal to paddr here; the
    LMA!=VMA case is exercised separately via ``build_elf32_lma``.
    """
    ehsize = struct.calcsize(ELF32_EHDR)
    phentsize = struct.calcsize(ELF32_PHDR)
    phoff = ehsize
    nseg = len(segments)
    data_off = phoff + nseg * phentsize

    e_ident = bytes([0x7F, ord("E"), ord("L"), ord("F"), elfclass, 1, 1]) + bytes(9)
    ehdr = struct.pack(
        ELF32_EHDR,
        e_ident,
        2,          # e_type = ET_EXEC
        machine,    # e_machine
        1,          # e_version
        entry,      # e_entry
        phoff,      # e_phoff
        0,          # e_shoff (no sections)
        0,          # e_flags
        ehsize,     # e_ehsize
        phentsize,  # e_phentsize
        nseg,       # e_phnum
        0,          # e_shentsize
        0,          # e_shnum
        0,          # e_shstrndx
    )

    phdrs = b""
    blobs = b""
    off = data_off
    for paddr, data, memsz in segments:
        vaddr = paddr
        phdrs += struct.pack(
            ELF32_PHDR,
            PT_LOAD,        # p_type
            off,            # p_offset
            vaddr,          # p_vaddr
            paddr,          # p_paddr
            len(data),      # p_filesz
            memsz,          # p_memsz
            0x5,            # p_flags = R+X
            0x1000,         # p_align
        )
        blobs += data
        off += len(data)

    return ehdr + phdrs + blobs


def test_parse_single_segment():
    payload = bytes(range(4, 4 + 32))
    img = parse_elf(build_elf32([(0x20000000, payload, len(payload))], entry=0x20000010))
    assert img.entry == 0x20000010
    assert len(img.segments) == 1
    seg = img.segments[0]
    assert seg.paddr == 0x20000000
    assert seg.data == payload
    assert img.total_bytes == len(payload)


def test_parse_uses_paddr_not_vaddr():
    """A segment whose LMA differs from its VMA must be loaded at the LMA."""
    payload = b"\xde\xad\xbe\xef"
    # Hand-build with paddr != vaddr.
    ehsize = struct.calcsize(ELF32_EHDR)
    phentsize = struct.calcsize(ELF32_PHDR)
    phoff = ehsize
    data_off = phoff + phentsize
    e_ident = bytes([0x7F, ord("E"), ord("L"), ord("F"), 1, 1, 1]) + bytes(9)
    ehdr = struct.pack(
        ELF32_EHDR, e_ident, 2, EM_RISCV, 1, 0x20000000, phoff, 0, 0,
        ehsize, phentsize, 1, 0, 0, 0,
    )
    phdr = struct.pack(
        ELF32_PHDR, PT_LOAD, data_off,
        0x80000000,   # p_vaddr  (run address)
        0x20000000,   # p_paddr  (load address)
        len(payload), len(payload), 0x5, 0x1000,
    )
    img = parse_elf(ehdr + phdr + payload)
    assert img.segments[0].paddr == 0x20000000  # LMA, not VMA


def test_bss_tail_not_loaded():
    """[filesz, memsz) is .bss -- only filesz bytes are handed to the loader."""
    payload = b"\x01\x02\x03\x04"
    img = parse_elf(build_elf32([(0x20000000, payload, 0x100)]))  # memsz >> filesz
    assert len(img.segments) == 1
    assert img.segments[0].data == payload  # exactly filesz, no zero padding


def test_pure_bss_segment_skipped():
    img = parse_elf(build_elf32([
        (0x20000000, b"\xaa\xbb\xcc\xdd", 4),
        (0x20001000, b"", 0x40),   # p_filesz == 0 -> pure bss, skipped
    ]))
    assert len(img.segments) == 1
    assert img.segments[0].paddr == 0x20000000


def test_multi_segment_order_preserved():
    a = b"AAAA"
    b = b"BBBBBBBB"
    img = parse_elf(build_elf32([
        (0x20000000, a, 4),
        (0x20000100, b, 8),
    ]))
    assert [s.paddr for s in img.segments] == [0x20000000, 0x20000100]
    assert img.total_bytes == len(a) + len(b)


def test_reject_non_elf():
    with pytest.raises(ImageError):
        parse_elf(b"\x7fnotelf-garbage-header-bytes-xxxxxxxx")


def test_reject_wrong_machine():
    img = build_elf32([(0x20000000, b"\x00\x00\x00\x00", 4)], machine=40)  # EM_ARM
    with pytest.raises(ImageError, match="RISC-V"):
        parse_elf(img)


def test_reject_64bit():
    img = build_elf32([(0x20000000, b"\x00\x00\x00\x00", 4)], elfclass=2)  # ELFCLASS64
    with pytest.raises(ImageError, match="32-bit"):
        parse_elf(img)


def test_reject_no_loadable_segments():
    with pytest.raises(ImageError, match="no loadable"):
        parse_elf(build_elf32([(0x20000000, b"", 0x40)]))


# -- end-to-end through the mock DTM -----------------------------------------
def test_load_elf_roundtrip_via_target():
    t = Target.open_mock()
    payload = bytes((i * 7) & 0xFF for i in range(64))
    elf = build_elf32([(0x20000000, payload, len(payload))], entry=0x20000000)
    t.halt()
    img = t.load_elf(elf, verify=True)
    assert img.entry == 0x20000000
    # Read the image straight back through SBA.
    assert t.read_mem(0x20000000, len(payload)) == payload
    t.close()


def test_load_elf_multi_segment_via_target():
    t = Target.open_mock()
    a = bytes(range(16))
    b = bytes(range(200, 200 + 24))
    elf = build_elf32([(0x20000000, a, 16), (0x20000800, b, 24)])
    t.halt()
    t.load_elf(elf, verify=True)
    assert t.read_mem(0x20000000, len(a)) == a
    assert t.read_mem(0x20000800, len(b)) == b
    t.close()
