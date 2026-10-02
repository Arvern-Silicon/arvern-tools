# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.progress
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""A tiny, dependency-free progress bar for the firmware loader.

The load/verify paths call a ``progress(done, total, phase)`` callback as bytes
move over the (slow) DTM link; :class:`ProgressReporter` turns that into a
carriage-return bar on stderr. It self-disables when the stream is not a TTY
(so piped/CI output stays clean) and needs no ``tqdm``/``rich`` dependency.
"""

from __future__ import annotations

import sys


def human_bytes(n: int) -> str:
    """Format a byte count as ``B`` / ``KiB`` / ``MiB``."""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n / (1024 * 1024):.1f} MiB"


class ProgressReporter:
    """Render ``progress(done, total, phase)`` calls as a stderr bar.

    Usable as the ``progress`` callback directly (it is callable). Bars are
    drawn per ``phase`` string (e.g. ``"write"`` then ``"verify"``); each phase
    finalises with a newline when it reaches ``total`` or the phase changes.
    """

    def __init__(self, stream=None, enabled=None, width: int = 28):
        self.stream = stream if stream is not None else sys.stderr
        # enabled=None -> auto: on only for an interactive TTY.
        self.enabled = self.stream.isatty() if enabled is None else bool(enabled)
        self.width = width
        self._phase = None

    def __call__(self, done: int, total: int, phase: str) -> None:
        if not self.enabled:
            return
        if phase != self._phase:
            if self._phase is not None:
                self.stream.write("\n")   # finish a phase that never hit total
            self._phase = phase
        frac = (done / total) if total else 1.0
        filled = int(frac * self.width)
        bar = "#" * filled + "-" * (self.width - filled)
        self.stream.write(
            f"\r{phase:<7} [{bar}] {frac * 100:3.0f}%  "
            f"{human_bytes(done)}/{human_bytes(total)}"
        )
        self.stream.flush()
        if total and done >= total:
            self.stream.write("\n")
            self.stream.flush()
            self._phase = None

    def close(self) -> None:
        """Terminate a partially-drawn line (e.g. after an error mid-load)."""
        if self.enabled and self._phase is not None:
            self.stream.write("\n")
            self.stream.flush()
            self._phase = None
