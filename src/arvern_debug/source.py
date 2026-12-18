# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.source
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Address -> C source line mapping from an ELF's DWARF ``.debug_line`` table.

Backs the GUI's "C & Assembler" code view: given a program address, find the
source file + line it came from (compile the firmware with ``-g``), and read
that line from disk. Uses pyelftools (the ``[elf]`` extra), handling both the
DWARF <=4 (1-based) and DWARF 5 (0-based) file/directory indexing.

Degrades gracefully everywhere: an ELF with no debug info yields an empty map,
and a source file missing on the host yields ``None`` for its text -- the caller
still shows ``file:line`` even when it cannot show the source itself.
"""

from __future__ import annotations

import bisect
import os

from .errors import ImageError


def _decode(v) -> str:
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)


class SourceMap:
    """Sorted address -> (file, line) index over a DWARF line program."""

    def __init__(self, rows):
        # rows: list of (addr, filepath, line), sorted by addr ascending. A row
        # with filepath None is an end-of-sequence sentinel: addresses from it
        # up to the next real row belong to no source line (gaps between
        # functions/CUs, padding, data) and must not inherit the previous line.
        self._rows = rows
        self._addrs = [r[0] for r in rows]
        self._src_cache: dict = {}
        self._n = sum(1 for r in rows if r[1] is not None)

    def __bool__(self) -> bool:
        return self._n > 0

    def __len__(self) -> int:
        return self._n

    @classmethod
    def from_elf(cls, path: str) -> "SourceMap":
        """Build a map from ``path``'s DWARF line info (empty if none present)."""
        try:
            from elftools.elf.elffile import ELFFile
        except ImportError as exc:  # pragma: no cover - covered by the [elf] extra
            raise ImageError(
                "source view needs pyelftools -- install the extra:\n"
                "    pip install '.[elf]' in the arvern-tools checkout"
            ) from exc

        rows = []
        with open(path, "rb") as fh:
            elf = ELFFile(fh)
            if not elf.has_dwarf_info():
                return cls([])
            dwarf = elf.get_dwarf_info()
            for cu in dwarf.iter_CUs():
                lp = dwarf.line_program_for_CU(cu)
                if lp is None:
                    continue
                comp_dir = ""
                cu_die = cu.get_top_DIE()
                if "DW_AT_comp_dir" in cu_die.attributes:
                    comp_dir = _decode(cu_die.attributes["DW_AT_comp_dir"].value)
                files = _file_table(lp, comp_dir)
                for entry in lp.get_entries():
                    st = entry.state
                    if st is None:
                        continue
                    if st.end_sequence:
                        # The end_sequence address is one past the sequence's
                        # last instruction: mark it so loc() stops there.
                        rows.append((st.address, None, 0))
                        continue
                    rows.append((st.address, files.get(st.file, f"<file {st.file}>"), st.line))
        # A new sequence often starts exactly where the previous one ended: sort
        # the sentinel first so bisect_right lands on the real row.
        rows.sort(key=lambda r: (r[0], r[1] is not None))
        return cls(rows)

    def loc(self, addr: int):
        """Return ``(filepath, line)`` covering ``addr``, or ``None``."""
        if not self._addrs:
            return None
        i = bisect.bisect_right(self._addrs, addr) - 1
        if i < 0:
            return None
        _, fname, line = self._rows[i]
        if fname is None:
            return None                       # past the end of a line sequence
        return (fname, line)

    def source_line(self, filepath: str, lineno: int):
        """Return the text of ``filepath:lineno``, or ``None`` if unreadable."""
        lines = self._src_cache.get(filepath)
        if lines is None:
            try:
                with open(filepath, "r", errors="replace") as fh:
                    lines = fh.read().splitlines()
            except OSError:
                lines = []
            self._src_cache[filepath] = lines
        return lines[lineno - 1] if 1 <= lineno <= len(lines) else None


def _file_table(lp, comp_dir: str) -> dict:
    """Resolve a line program's file indices to host paths (DWARF <=4 and 5)."""
    header = lp.header
    version = header["version"]
    include_dirs = list(header["include_directory"])
    file_entries = list(header["file_entry"])
    table = {}
    for i, fe in enumerate(file_entries):
        # DWARF 5 file/dir tables are 0-based; earlier versions are 1-based.
        idx = i if version >= 5 else i + 1
        name = _decode(fe.name)
        directory = ""
        di = fe.dir_index
        if version >= 5:
            if 0 <= di < len(include_dirs):
                directory = _decode(include_dirs[di])
        elif di > 0 and di - 1 < len(include_dirs):
            directory = _decode(include_dirs[di - 1])
        path = name if os.path.isabs(name) else os.path.join(directory, name)
        if comp_dir and not os.path.isabs(path):
            path = os.path.join(comp_dir, path)
        table[idx] = os.path.normpath(path)
    return table
