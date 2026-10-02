# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.session
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Qt-free debug-session primitives shared by the GUI controller and the
gdbserver: Sdtrig trigger allocation and the step-off dance.

A HW trigger fires on the instruction *at* its address (execute breakpoint) or
*before* a watched access completes (data watchpoint), so resuming/stepping with
it still armed re-fires immediately and never advances. The fix is the same for
both front-ends -- disable the offending trigger(s) for a single step, then
restore -- so it lives here once rather than being copied (and drifting).
"""

from __future__ import annotations

from .dm import MCONTROL6_HIT0, REGNO_DCSR


def free_trigger(trigger_count: int, used: set):
    """Lowest unused Sdtrig index in ``[0, trigger_count)``, or ``None``."""
    return next((i for i in range(trigger_count) if i not in used), None)


def halted_cause(target) -> int:
    """dcsr.cause (1-5) of the current halt."""
    return (target.read_csr(REGNO_DCSR) >> 6) & 0x7


def step_off_exec_trigger(target, index: int, addr: int) -> None:
    """Single-step past an execute breakpoint at ``addr`` (trigger ``index``),
    with that trigger momentarily cleared so it can't re-fire on the step."""
    target.dm.clear_trigger(index)
    try:
        target.step()
    finally:
        target.dm.set_exec_trigger(index, addr)


def step_off_watchpoints(target, wp_indices) -> None:
    """Single-step past a data-watchpoint access with every watchpoint trigger
    disabled (``tdata1=0``, ``tdata2``/range preserved), then restore them --
    ``hit0`` cleared so a stale hit isn't re-latched."""
    saved = {i: target.dm.read_trigger_tdata1(i) for i in wp_indices}
    for i in saved:
        target.dm.write_trigger_tdata1(i, 0)
    try:
        target.step()
    finally:
        for i, tdata1 in saved.items():
            target.dm.write_trigger_tdata1(i, tdata1 & ~MCONTROL6_HIT0)
