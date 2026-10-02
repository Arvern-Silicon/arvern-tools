# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.symbols
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""ELF function-symbol table for the disassembly view.

Maps addresses to function names so the code view can print ``main:`` labels and
resolve a branch/call target to ``<name+0xoff>``. Uses pyelftools (the ``[elf]``
extra); an ELF without a symbol table yields an empty (falsey) table.
"""

from __future__ import annotations

import bisect

from .errors import ImageError


class SymbolTable:
    """Address -> function-name lookup over an ELF's ``.symtab``."""

    def __init__(self, funcs):
        # funcs: sorted list of (addr, size, name)
        self._funcs = funcs
        self._addrs = [f[0] for f in funcs]
        self._by_addr = {f[0]: f[2] for f in funcs}

    def __bool__(self) -> bool:
        return bool(self._funcs)

    def __len__(self) -> int:
        return len(self._funcs)

    @classmethod
    def from_elf(cls, path: str) -> "SymbolTable":
        try:
            from elftools.elf.elffile import ELFFile
        except ImportError as exc:  # pragma: no cover - covered by the [elf] extra
            raise ImageError(
                "symbols need pyelftools -- pip install '.[elf]' in the arvern-tools checkout"
            ) from exc

        funcs, seen = [], set()
        with open(path, "rb") as fh:
            elf = ELFFile(fh)
            symtab = (elf.get_section_by_name(".symtab")
                      or elf.get_section_by_name(".dynsym"))
            if symtab is not None:
                for sym in symtab.iter_symbols():
                    if (sym["st_info"]["type"] == "STT_FUNC"
                            and sym["st_value"] and sym.name
                            and sym["st_value"] not in seen):
                        seen.add(sym["st_value"])
                        funcs.append((sym["st_value"], sym["st_size"], sym.name))
        funcs.sort(key=lambda f: f[0])
        return cls(funcs)

    def functions(self):
        """The sorted list of ``(addr, size, name)`` function symbols."""
        return self._funcs

    def label(self, addr: int):
        """Function name if ``addr`` is exactly a function entry, else ``None``."""
        return self._by_addr.get(addr)

    def resolve(self, addr: int):
        """``name`` / ``name+0xoff`` if ``addr`` is inside a function, else ``None``."""
        if not self._addrs:
            return None
        i = bisect.bisect_right(self._addrs, addr) - 1
        if i < 0:
            return None
        base, size, name = self._funcs[i]
        if size and addr >= base + size:
            return None                       # in a gap past this function
        off = addr - base
        return name if off == 0 else f"{name}+0x{off:x}"


class VariableTable:
    """Data-symbol (``STT_OBJECT``) table for the memory view.

    Lists global/static variables (name, address, size) from an ELF's
    ``.symtab`` so the memory panel can show their values and set watchpoints on
    them. Mirrors :class:`SymbolTable` but for data rather than code.
    """

    def __init__(self, variables):
        # variables: sorted list of (addr, size, name)
        self._vars = variables

    def __bool__(self) -> bool:
        return bool(self._vars)

    def __len__(self) -> int:
        return len(self._vars)

    @classmethod
    def from_elf(cls, path: str) -> "VariableTable":
        try:
            from elftools.elf.elffile import ELFFile
        except ImportError as exc:  # pragma: no cover - covered by the [elf] extra
            raise ImageError(
                "symbols need pyelftools -- pip install '.[elf]' in the arvern-tools checkout"
            ) from exc

        variables, seen = [], set()
        with open(path, "rb") as fh:
            elf = ELFFile(fh)
            symtab = (elf.get_section_by_name(".symtab")
                      or elf.get_section_by_name(".dynsym"))
            if symtab is not None:
                for sym in symtab.iter_symbols():
                    if (sym["st_info"]["type"] == "STT_OBJECT"
                            and sym["st_value"] and sym.name
                            and sym["st_value"] not in seen):
                        seen.add(sym["st_value"])
                        variables.append((sym["st_value"], sym["st_size"], sym.name))
        variables.sort(key=lambda v: v[0])
        return cls(variables)

    def variables(self):
        """The sorted list of ``(addr, size, name)`` data symbols."""
        return self._vars

    def resolve(self, addr: int):
        """``name`` / ``name+0xoff`` if ``addr`` falls inside a variable, else ``None``."""
        if not self._vars:
            return None
        addrs = [v[0] for v in self._vars]
        i = bisect.bisect_right(addrs, addr) - 1
        if i < 0:
            return None
        base, size, name = self._vars[i]
        if size and addr >= base + size:
            return None                       # in a gap past this variable
        off = addr - base
        return name if off == 0 else f"{name}+0x{off:x}"
