"""argparse ``type=`` helpers shared by the command-line front ends
(``arvern-cli``, ``arvern-loader``, ``arvern-gdbserver``), so a bad option is
rejected with a clear usage error before any link is opened."""

from __future__ import annotations

import argparse


def ranged_int(name: str, lo: int, hi: int):
    """argparse type: an int in any base (0x.., 0b.., decimal), checked against
    ``lo..hi``."""
    def parse(s: str) -> int:
        try:
            v = int(s, 0)
        except ValueError:
            raise argparse.ArgumentTypeError(f"invalid {name}: {s!r}") from None
        if not lo <= v <= hi:
            raise argparse.ArgumentTypeError(
                f"{name} {s} out of range (0x{lo:x}..0x{hi:x})" if hi > 99
                else f"{name} {s} out of range ({lo}..{hi})")
        return v
    parse.__name__ = name.replace(" ", "_")
    return parse


def positive_int(s: str) -> int:
    """argparse type: an int in any base that must be > 0 (baud rates)."""
    try:
        v = int(s, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {s!r}") from None
    if v <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {s}")
    return v


i2c_addr = ranged_int("I2C address", 0, 0x7F)
