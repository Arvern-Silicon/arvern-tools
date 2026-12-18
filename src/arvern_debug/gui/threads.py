# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.gui.threads
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Worker-thread teardown shared by both GUIs.

Qt aborts the whole process ("QThread: Destroyed while thread is still
running") if a ``QThread`` object is destroyed before its thread has exited --
which is exactly what happens when a window closes with a fixed ``wait()`` that
times out while the worker is still inside blocking I/O. These helpers never
destroy a running thread: past the bounded wait the thread is detached from
its window and kept alive until it finishes on its own.
"""

from __future__ import annotations

#: How long a closing window blocks for its worker thread. Generous: normal
#: teardown is milliseconds, and dead-link I/O ends at the transport timeout.
THREAD_STOP_MS = 10_000

# Threads (and the objects they run) that outlived their window.
_orphans: list = []


def keep_until_finished(thread, *objs) -> None:
    """Keep ``thread`` (and ``objs``, e.g. its worker) alive until it finishes.

    Reparents the thread off its window, so the window's destruction no longer
    takes the running thread with it. The references are deliberately never
    dropped: releasing them from ``finished`` would run on the worker thread
    itself and could delete the QThread mid-emit. This path is rare (a worker
    stuck past :data:`THREAD_STOP_MS`), so holding one finished object is free.
    """
    if thread.isFinished():
        return
    thread.setParent(None)
    _orphans.append((thread, objs))
