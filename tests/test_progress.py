# SPDX-License-Identifier: BSD-3-Clause
"""Progress-callback and renderer tests for the firmware loader."""

import io

from arvern_debug.progress import ProgressReporter, human_bytes
from arvern_debug.target import Target
from tests.test_elf import build_elf32


class Recorder:
    """Collects progress(done, total, phase) calls."""

    def __init__(self):
        self.calls = []

    def __call__(self, done, total, phase):
        self.calls.append((done, total, phase))

    def phase(self, name):
        return [(d, t) for (d, t, p) in self.calls if p == name]


# -- human_bytes --------------------------------------------------------------
def test_human_bytes():
    assert human_bytes(512) == "512 B"
    assert human_bytes(1024) == "1.0 KiB"
    assert human_bytes(1536) == "1.5 KiB"
    assert human_bytes(2 * 1024 * 1024) == "2.0 MiB"


# -- callback semantics through the mock Target -------------------------------
def test_load_binary_progress_monotonic_reaches_total():
    t = Target.open_mock()
    t.halt()
    payload = bytes((i * 3) & 0xFF for i in range(3000))  # spans multiple batches
    rec = Recorder()
    t.load_binary(0x20000000, payload, verify=True, progress=rec)

    for name in ("write", "verify"):
        pts = rec.phase(name)
        assert pts, f"no {name} progress"
        dones = [d for d, _ in pts]
        assert dones == sorted(dones)          # monotonic non-decreasing
        assert all(tot == len(payload) for _, tot in pts)
        assert pts[-1] == (len(payload), len(payload))  # ends at 100%
    t.close()


def test_small_image_gets_fine_steps():
    """A few-KiB image must report fine-grained progress, not coarse jumps."""
    t = Target.open_mock()
    t.halt()
    payload = bytes(4096)          # 4 KiB
    rec = Recorder()
    t.load_binary(0x20000000, payload, verify=False, progress=rec)
    steps = rec.phase("write")
    assert len(steps) >= 20        # smooth: many small increments
    # no single increment jumps more than ~10% of the image
    prev = 0
    for done, total in steps:
        assert (done - prev) <= total * 0.10
        prev = done
    t.close()


def test_load_uses_one_block_op_per_segment():
    """A segment loads via exactly one SBA block op per phase.

    Pins the single-op-per-segment contract: one write block op and one verify
    block op for the whole image, each a single SBA address setup + pipelined
    stream -- not a per-chunk restart.
    """
    t = Target.open_mock()
    t.halt()
    calls = {"write": 0, "read": 0}
    orig_w, orig_r = t.dm.write_mem_block, t.dm.read_mem_block

    def counted_w(addr, words, progress=None):
        calls["write"] += 1
        return orig_w(addr, words, progress=progress)

    def counted_r(addr, nwords, progress=None):
        calls["read"] += 1
        return orig_r(addr, nwords, progress=progress)

    t.dm.write_mem_block = counted_w
    t.dm.read_mem_block = counted_r
    t.load_binary(0x20000000, bytes(8192), verify=True)  # 8 KiB, aligned
    assert calls["write"] == 1   # whole image written in one block op
    assert calls["read"] == 1    # whole image verified in one block op
    t.close()


def test_load_binary_no_verify_has_no_verify_phase():
    t = Target.open_mock()
    t.halt()
    rec = Recorder()
    t.load_binary(0x20000000, bytes(1500), verify=False, progress=rec)
    assert rec.phase("write")
    assert rec.phase("verify") == []
    t.close()


def test_load_elf_progress_is_cumulative_across_segments():
    t = Target.open_mock()
    t.halt()
    a = bytes(range(256)) * 5     # 1280 B
    b = bytes(range(200)) * 4     # 800 B
    total = len(a) + len(b)
    elf = build_elf32([(0x20000000, a, len(a)), (0x20000800, b, len(b))])
    rec = Recorder()
    t.load_elf(elf, verify=True, progress=rec)

    for name in ("write", "verify"):
        pts = rec.phase(name)
        dones = [d for d, _ in pts]
        assert dones == sorted(dones)              # one continuous pass
        assert all(tot == total for _, tot in pts)  # total is whole image
        assert pts[-1] == (total, total)
    # write pass fully precedes verify pass (clean phase separation)
    phases = [p for _, _, p in rec.calls]
    assert phases == sorted(phases, key=lambda p: 0 if p == "write" else 1)
    t.close()


# -- renderer -----------------------------------------------------------------
def test_reporter_disabled_writes_nothing():
    buf = io.StringIO()
    r = ProgressReporter(stream=buf, enabled=False)
    r(50, 100, "write")
    r(100, 100, "write")
    assert buf.getvalue() == ""


def test_reporter_enabled_draws_bar_and_newline_on_complete():
    buf = io.StringIO()
    r = ProgressReporter(stream=buf, enabled=True, width=10)
    r(50, 100, "write")
    r(100, 100, "write")
    out = buf.getvalue()
    assert "write" in out
    assert "\r" in out              # in-place redraw
    assert "50%" in out and "100%" in out
    assert out.endswith("\n")       # finalised when it hit total


def test_reporter_auto_disables_on_non_tty():
    # A StringIO is not a TTY -> auto (enabled=None) should disable.
    r = ProgressReporter(stream=io.StringIO(), enabled=None)
    assert r.enabled is False
