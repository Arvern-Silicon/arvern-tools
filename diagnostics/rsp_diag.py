#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""RSP (GDB remote protocol) diagnostic for a running arvern-gdbserver.

The sibling diagnostics check the *link* layers (uart/i2c/jtag). This one checks
the layer above them: it connects to `arvern-gdbserver` over TCP and replays a
full GDB attach handshake itself, so it answers the one question a debugging
session cannot -- **is the server healthy, or is the IDE at fault?**

`arvern-gdbserver --trace` shows what the IDE *asked for*, which is no help when
the IDE is the suspect. This drives the server with a known-good sequence
instead, and reports the exact packet that got no answer.

    python diagnostics/rsp_diag.py                      # localhost:3333
    python diagnostics/rsp_diag.py --port 3333 --run
    python diagnostics/rsp_diag.py --host 192.168.1.5

Close the IDE first: the server accepts ONE client at a time.

`--run` additionally resumes the core and watches for a stop, separating "the
server cannot start the firmware" from "the IDE never asked it to". Exit code
0 = healthy.
"""
import argparse
import socket
import time

from _common import Diag

# A GDB attach handshake, in the order a real client sends it. Each entry is
# (packet, label); a reply of "" is legitimate for unsupported packets, so the
# check is "did the server answer at all", not "did it answer non-empty".
HANDSHAKE = [
    ("qSupported:multiprocess+;swbreak+;hwbreak+;vContSupported+;error-message+",
     "qSupported (feature negotiation)"),
    ("vCont?",                                "vCont? (resume capabilities)"),
    ("vMustReplyEmpty",                       "vMustReplyEmpty (protocol probe)"),
    ("Hg0",                                   "Hg0 (select thread)"),
    ("qXfer:features:read:target.xml:0,1000", "target.xml (register layout)"),
    ("?",                                     "? (stop reason)"),
    ("qfThreadInfo",                          "qfThreadInfo (thread list)"),
    ("qAttached",                             "qAttached"),
    ("qC",                                    "qC (current thread)"),
    ("qOffsets",                              "qOffsets (section offsets)"),
    ("g",                                     "g (read all registers)"),
    ("qSymbol::",                             "qSymbol (symbol lookup)"),
    ("qThreadExtraInfo,1",                    "qThreadExtraInfo (thread state)"),
    ("m20000000,40",                          "m (read memory at reset vector)"),
]


def _frame(payload: str) -> bytes:
    body = payload.encode()
    return b"$" + body + b"#" + f"{sum(body) & 0xFF:02x}".encode()


def _recv(sock, timeout):
    """Collect one reply (ack + packet).

    Returns the bytes received, ``b""`` if the peer simply never answered, or
    ``None`` if the connection dropped -- a distinct failure worth naming, since
    "the server closed on me" and "the server went quiet" have different causes.
    """
    buf, deadline = b"", time.time() + timeout
    sock.settimeout(0.2)
    while time.time() < deadline:
        try:
            chunk = sock.recv(65536)
        except (socket.timeout, TimeoutError):
            if buf:
                break
            continue
        except OSError:
            return buf or None           # reset/closed mid-exchange
        if not chunk:                    # orderly close
            return buf or None
        buf += chunk
        if b"#" in buf and len(buf.split(b"#")[-1]) >= 2:
            break
    return buf


def full_check(args):
    d = Diag(f"RSP diagnostic ({args.host}:{args.port})")

    try:
        sock = socket.create_connection((args.host, args.port),
                                        timeout=args.timeout)
    except OSError as exc:
        d.fail("connect to gdbserver", str(exc),
               "is arvern-gdbserver running, and is the IDE disconnected? "
               "The server accepts one client at a time.")
        return d.done()
    d.ok("connect to gdbserver", f"{args.host}:{args.port}")

    try:
        for pkt, label in HANDSHAKE:
            t0 = time.time()
            sock.sendall(_frame(pkt))
            reply = _recv(sock, args.timeout)
            ms = (time.time() - t0) * 1000.0
            if reply is None:
                d.fail(label, "connection closed by the peer",
                       "the server dropped the link on this packet. If it also "
                       "exited, check its log; if something else is listening "
                       "on this port, it is not arvern-gdbserver.")
                return d.done()
            if not reply:
                d.fail(label, f"no reply after {ms:.0f} ms",
                       "the server stalled on this packet -- capture it with "
                       "`arvern-gdbserver --trace` and report the packet above.")
                return d.done()
            # A slow reply is the desync trigger: GDB's default remotetimeout is
            # 2 s, and a late answer lands against the *next* request.
            if ms > 1000.0:
                d.warn(label, f"{ms:.0f} ms -- slow")
                d.note("over 1 s; GDB's default remotetimeout is 2 s. See "
                       "doc/troubleshooting.md on session desync.")
            else:
                d.ok(label, f"{ms:.0f} ms")

        if args.run:
            sock.sendall(_frame("vCont;c"))
            ack = _recv(sock, 2.0)
            if not ack:
                d.fail("vCont;c (resume)", "no acknowledgement")
                return d.done()
            d.ok("vCont;c (resume)", "core running")
            d.note("firmware should now be executing (LEDs moving, RTT output, "
                   "...). If it is not, the image is missing or wrong -- the "
                   "server is fine.")
            stop = _recv(sock, args.run_wait)
            if stop:
                d.note(f"stopped again after <{args.run_wait:.0f}s: {stop[:48]!r}")
            else:
                d.note(f"still running after {args.run_wait:.0f}s "
                       "(expected, with no breakpoint set)")
    finally:
        sock.close()

    return d.done()


def main():
    p = argparse.ArgumentParser(
        description="RSP diagnostic for a running arvern-gdbserver.")
    p.add_argument("--host", default="localhost",
                   help="gdbserver host (default localhost)")
    p.add_argument("--port", type=int, default=3333,
                   help="gdbserver port (default 3333)")
    p.add_argument("--timeout", type=float, default=5.0,
                   help="per-packet reply timeout in seconds (default 5)")
    p.add_argument("--run", action="store_true",
                   help="also resume the core and watch for a stop")
    p.add_argument("--run-wait", type=float, default=5.0, dest="run_wait",
                   help="seconds to watch for a stop after --run (default 5)")
    return full_check(p.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
