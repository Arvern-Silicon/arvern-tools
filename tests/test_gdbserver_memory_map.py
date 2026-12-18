# SPDX-License-Identifier: BSD-3-Clause
"""--memory-map: parsing, the XML GDB reads, and advertising it."""

import re

import pytest

from arvern_debug.gdbserver import (
    GdbStub,
    _memory_map_xml,
    build_parser,
    parse_memory_map,
)
from arvern_debug.mock import MockDm
from arvern_debug.target import Target


def _regions(xml):
    return [(k, int(s, 16), int(n, 16)) for k, s, n in
            re.findall(r'<memory type="(\w+)" start="(0x[0-9a-f]+)" '
                       r'length="(0x[0-9a-f]+)"/>', xml)]


def test_parse_entries_sizes_and_order():
    assert parse_memory_map("ram:0x80000000+32K, rom:0x20000000+0x8000") == [
        ("rom", 0x20000000, 0x8000), ("ram", 0x80000000, 0x8000)]
    assert parse_memory_map("ROM:0+1M") == [("rom", 0, 1 << 20)]


def test_parse_from_file_with_comments(tmp_path):
    f = tmp_path / "chip.map"
    f.write_text("# chip_example\nrom:0x20000000+32K   # boot ROM\n\nram:0x80000000+32K\n")
    assert parse_memory_map(f"@{f}") == [("rom", 0x20000000, 0x8000),
                                         ("ram", 0x80000000, 0x8000)]


@pytest.mark.parametrize("spec", [
    "flash:0+1K",                 # unsupported type
    "rom:0x1000",                 # no size
    "rom:zz+4",                   # bad number
    "rom:0xFFFFF000+8K",          # past 4 GB
    "rom:0+0",                    # empty
    "rom:0+8K,ram:0x1000+4K",     # overlap
])
def test_parse_rejects(spec):
    with pytest.raises(ValueError):
        parse_memory_map(spec)


def test_xml_fills_gaps_with_ram_and_covers_4gb():
    regions = _regions(_memory_map_xml(parse_memory_map("rom:0x20000000+32K")))
    assert regions == [("ram", 0, 0x20000000), ("rom", 0x20000000, 0x8000),
                       ("ram", 0x20008000, (1 << 32) - 0x20008000)]
    # contiguous, no holes: GDB refuses accesses outside the map
    assert sum(n for _k, _s, n in regions) == 1 << 32


def test_xml_region_at_the_edges():
    regions = _regions(_memory_map_xml(parse_memory_map("rom:0+4K,rom:0xFFFFF000+4K")))
    assert regions == [("rom", 0, 0x1000), ("ram", 0x1000, 0xFFFFE000),
                       ("rom", 0xFFFFF000, 0x1000)]


def test_stub_advertises_and_serves_memory_map():
    t = Target.open_mock(MockDm(trigger_count=2))
    stub = GdbStub(t, memory_map=parse_memory_map("rom:0x20000000+32K"))
    assert "qXfer:memory-map:read+" in stub.dispatch("qSupported:xmlRegisters=i386")
    xml, off = "", 0
    while True:                                   # chunked like GDB reads it
        chunk = stub.dispatch(f"qXfer:memory-map:read::{off:x},40")
        xml += chunk[1:]
        off += len(chunk) - 1
        if chunk[0] == "l":
            break
    assert ("rom", 0x20000000, 0x8000) in _regions(xml)


def test_stub_without_map_does_not_advertise_it():
    t = Target.open_mock(MockDm(trigger_count=2))
    stub = GdbStub(t)
    assert "memory-map" not in stub.dispatch("qSupported")
    assert stub.dispatch("qXfer:memory-map:read::0,100") == ""


def test_cli_option_parses_and_reports_errors(capsys):
    args = build_parser().parse_args(["--cli", "--memory-map", "rom:0x20000000+32K"])
    assert args.memory_map == [("rom", 0x20000000, 0x8000)]
    assert build_parser().parse_args(["--cli"]).memory_map is None
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--cli", "--memory-map", "rom:0x1000"])
    assert exc.value.code == 2
    assert "START+SIZE" in capsys.readouterr().err
