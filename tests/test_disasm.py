# SPDX-License-Identifier: BSD-3-Clause
"""RV32 disassembly wrapper tests (skip if capstone / the [disasm] extra absent)."""

import shutil
import subprocess

import pytest

pytest.importorskip("capstone")

from arvern_debug.disasm import disassemble, disassemble_elf  # noqa: E402

_GCC = shutil.which("riscv-none-elf-gcc") or shutil.which("riscv64-unknown-elf-gcc")


def test_disassemble_i_m_and_compressed():
    # nop (0x00000013) | mul a0,a0,a1 (0x02b50533) | c.li a0,0 (0x4501) | c.jr ra (0x8082)
    blob = (bytes.fromhex("13000000") + bytes.fromhex("3305b502")
            + bytes.fromhex("0145") + bytes.fromhex("8280"))
    ins = disassemble(blob, 0x20000000)

    assert [i.size for i in ins] == [4, 4, 2, 2]          # 32-bit then compressed
    assert [i.addr for i in ins] == [0x20000000, 0x20000004, 0x20000008, 0x2000000A]
    mnem = [i.mnemonic for i in ins]
    assert mnem[0] == "nop"
    assert "mul" in mnem
    assert any(m.startswith("c.") for m in mnem)          # compressed decoded


def test_disassemble_spans_every_byte():
    # A 4-byte instruction followed by one stray byte that cannot form an insn:
    # the result must still account for the whole input (stray byte -> .insn).
    blob = bytes.fromhex("13000000") + b"\xab"
    ins = disassemble(blob, 0x1000)
    assert sum(i.size for i in ins) == len(blob)
    assert ins[-1].mnemonic == ".insn"
    assert ins[-1].size == 1


@pytest.mark.skipif(_GCC is None, reason="no RISC-V gcc available")
def test_disassemble_whole_elf(tmp_path):
    src = tmp_path / "t.c"
    src.write_text("int f(int a){return a+1;}\nint g(void){return f(2);}\n")
    elf = tmp_path / "t.elf"
    r = subprocess.run(
        [_GCC, "-march=rv32imc", "-mabi=ilp32", "-O0", "-nostdlib",
         "-ffreestanding", "-Ttext=0x20000000", "-o", str(elf), str(src)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not elf.exists():
        pytest.skip(f"riscv gcc could not build: {r.stderr[:200]}")

    ins = disassemble_elf(str(elf))
    assert len(ins) > 4                                   # both functions decoded
    assert all(0x20000000 <= i.addr < 0x20010000 for i in ins)  # in .text
    assert [i.addr for i in ins] == sorted(i.addr for i in ins)  # sorted by vaddr
