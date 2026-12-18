# SPDX-License-Identifier: BSD-3-Clause
"""DWARF source-map tests (skip if pyelftools / a RISC-V gcc is unavailable)."""

import shutil
import subprocess

import pytest

pytest.importorskip("elftools")

from arvern_debug.source import SourceMap  # noqa: E402


def test_loc_is_range_based():
    # rows cover [addr, next_addr); a query inside a range maps to that row.
    sm = SourceMap([(0x1000, "a.c", 10), (0x1008, "a.c", 11), (0x1010, "a.c", 12)])
    assert bool(sm) and len(sm) == 3
    assert sm.loc(0x0FFF) is None            # before the first entry
    assert sm.loc(0x1000) == ("a.c", 10)
    assert sm.loc(0x1004) == ("a.c", 10)     # inside the first range
    assert sm.loc(0x1008) == ("a.c", 11)
    assert sm.loc(0x9999) == ("a.c", 12)     # past the last -> last row


def test_end_sequence_sentinel_stops_mapping():
    # A line sequence ends at 0x1010 (end_sequence row -> sentinel); the next
    # starts at 0x2000. Addresses in the gap belong to no line; a sequence that
    # starts exactly where the previous ended still maps (sentinel sorts first).
    sm = SourceMap([(0x1000, "a.c", 10), (0x1008, "a.c", 11), (0x1010, None, 0),
                    (0x2000, "b.c", 5), (0x2004, None, 0),
                    (0x2004, "c.c", 7), (0x2008, None, 0)])
    assert len(sm) == 4                      # sentinels aren't source rows
    assert sm.loc(0x100C) == ("a.c", 11)
    assert sm.loc(0x1010) is None            # one past the sequence's last insn
    assert sm.loc(0x1800) is None            # gap between sequences
    assert sm.loc(0x2000) == ("b.c", 5)
    assert sm.loc(0x2004) == ("c.c", 7)      # back-to-back sequence
    assert sm.loc(0x9999) is None            # past the last sequence


def test_from_elf_without_dwarf_is_empty(tmp_path):
    from tests.test_elf import build_elf32
    elf = tmp_path / "nodwarf.elf"
    elf.write_bytes(build_elf32([(0x20000000, bytes(16), 16)]))
    sm = SourceMap.from_elf(str(elf))
    assert not sm and len(sm) == 0
    assert sm.loc(0x20000000) is None


_GCC = shutil.which("riscv-none-elf-gcc") or shutil.which("riscv64-unknown-elf-gcc")


@pytest.mark.skipif(_GCC is None, reason="no RISC-V gcc available")
def test_from_elf_maps_addresses_to_source(tmp_path):
    src = tmp_path / "t.c"
    src.write_text("int f(int a){\n  int b = a + 1;\n  return b;\n}\n")
    elf = tmp_path / "t.elf"
    r = subprocess.run(
        [_GCC, "-march=rv32imc", "-mabi=ilp32", "-g", "-O0", "-nostdlib",
         "-ffreestanding", "-Ttext=0x20000000", "-o", str(elf), str(src)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not elf.exists():
        pytest.skip(f"riscv gcc could not build a -g ELF: {r.stderr[:200]}")

    sm = SourceMap.from_elf(str(elf))
    assert sm and len(sm) >= 3
    addr, fname, line = sm._rows[0]
    assert fname.endswith("t.c") and line == 1
    assert sm.source_line(fname, 1) == "int f(int a){"
    assert sm.source_line(fname, 2) == "  int b = a + 1;"
    # loc() over the real address range resolves too
    assert sm.loc(addr)[1] == 1


def test_symboltable_empty_without_symtab(tmp_path):
    from arvern_debug.symbols import SymbolTable
    from tests.test_elf import build_elf32

    elf = tmp_path / "nosym.elf"
    elf.write_bytes(build_elf32([(0x20000000, bytes(16), 16)]))
    st = SymbolTable.from_elf(str(elf))
    assert not st
    assert st.label(0x20000000) is None and st.resolve(0x20000000) is None


@pytest.mark.skipif(_GCC is None, reason="no RISC-V gcc available")
def test_symboltable_resolves_functions(tmp_path):
    from arvern_debug.symbols import SymbolTable

    src = tmp_path / "s.c"
    src.write_text("int foo(int a){ return a + 1; }\nint bar(void){ return foo(2); }\n")
    elf = tmp_path / "s.elf"
    r = subprocess.run(
        [_GCC, "-march=rv32imc", "-mabi=ilp32", "-O0", "-nostdlib", "-ffreestanding",
         "-Ttext=0x20000000", "-o", str(elf), str(src)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not elf.exists():
        pytest.skip(f"riscv gcc could not build: {r.stderr[:200]}")

    st = SymbolTable.from_elf(str(elf))
    assert st and len(st) >= 2
    names = {n for _, _, n in st._funcs}
    assert {"foo", "bar"} <= names
    foo = next(a for a, _, n in st._funcs if n == "foo")
    assert st.label(foo) == "foo"           # exact entry
    assert st.resolve(foo + 2) == "foo+0x2"  # inside the function


def test_variabletable_empty_without_symtab(tmp_path):
    from arvern_debug.symbols import VariableTable
    from tests.test_elf import build_elf32

    elf = tmp_path / "novars.elf"
    elf.write_bytes(build_elf32([(0x20000000, bytes(16), 16)]))
    vt = VariableTable.from_elf(str(elf))
    assert not vt and len(vt) == 0 and vt.variables() == []


@pytest.mark.skipif(_GCC is None, reason="no RISC-V gcc available")
def test_variabletable_extracts_globals(tmp_path):
    from arvern_debug.symbols import VariableTable

    src = tmp_path / "v.c"
    # a scalar global and an array global -- both STT_OBJECT with distinct sizes
    src.write_text("int g_counter = 5;\nchar g_buf[32];\n"
                   "void _start(void){ g_counter = g_buf[0]; }\n")
    elf = tmp_path / "v.elf"
    r = subprocess.run(
        [_GCC, "-march=rv32imc", "-mabi=ilp32", "-O0", "-nostdlib", "-ffreestanding",
         "-Ttext=0x20000000", "-o", str(elf), str(src)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not elf.exists():
        pytest.skip(f"riscv gcc could not build: {r.stderr[:200]}")

    vt = VariableTable.from_elf(str(elf))
    assert vt
    by_name = {n: (a, s) for a, s, n in vt.variables()}
    assert "g_counter" in by_name and by_name["g_counter"][1] == 4   # int -> 4 bytes
    assert "g_buf" in by_name and by_name["g_buf"][1] == 32          # array -> 32 bytes


def test_variabletable_resolve():
    from arvern_debug.symbols import VariableTable

    vt = VariableTable([(0x1000, 4, "a"), (0x2000, 16, "buf")])
    assert vt.resolve(0x1000) == "a"            # exact base
    assert vt.resolve(0x2004) == "buf+0x4"      # inside the array
    assert vt.resolve(0x3000) is None           # in a gap past buf's 16 bytes
    assert VariableTable([]).resolve(0x1000) is None
