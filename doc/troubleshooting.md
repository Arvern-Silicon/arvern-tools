<p align="center">
  <img src="images/aRVern_light.png" alt="aRVern" width="180">
</p>

# Troubleshooting

A symptom → cause → fix guide. Most "it won't connect" problems are one of three
things: **the adapter doesn't match the synthesized transport**, **the wiring is
off**, or **a driver isn't set up**. Work top-down.

## First moves (do these before anything else)

1. **Check `DTM_TYPE`.** The chip is built for one transport; the host must match
   it (see [concepts.md](concepts.md)). A UART tool against an I2C build — or a
   USB-ISS driven as a plain COM port (`--adapter generic`, or the GUIs' plain
   **UART** item) — cannot connect, full stop. A cJTAG build (`DTM_TYPE=3`) is not
   driven by these tools: use a J-Link in its cJTAG mode
   (see [adapters.md](adapters.md#j-link-cjtag)).
2. **See the raw bytes.** `-vv` logs the raw frames on UART links (direct serial and
   USB-ISS serial mode); on I2C and JTAG it logs link setup only. `--trace` on the
   gdbserver logs the GDB↔server packets:
   ```bash
   arvern-cli -vv info
   arvern-gdbserver --cli --trace
   ```
3. **Run the adapter's probe.** Each adapter has a bring-up probe that isolates the
   link from the tools and dumps raw frames — see the table at the bottom.

---

## "auto-baud handshake failed (no 0x80 echo)" — UART

The DTM never echoed the `0x80` sync char. In likely order:

| Cause | Fix |
|-------|-----|
| **Wrong transport / adapter.** You pointed the *direct-serial* UART path at a **USB-ISS** (or an I2C/JTAG build). | A USB-ISS must be driven in its serial mode: the default `--adapter auto` does this, as does `--adapter usb-iss` or the GUIs' **UART (USB-ISS)** item. With `--adapter generic`, or the GUIs' plain **UART** item, the tool writes to its raw COM port and gets no echo. Confirm `DTM_TYPE=1`. |
| **TX/RX swapped**, or no common ground. | Host **TX → DTM RX**, host **RX ← DTM TX**, shared **GND**. When in doubt, swap TX/RX and retry. |
| **Debug interface disabled** in the build (`DEBUG_EN=0`). | Re-synthesize with the debug interface enabled. |
| **Baud too high for a USB-ISS.** ≥ ~500 000 gets flaky in serial mode. | Drop to `-b 400000` (or lower). Baud barely matters for interactive use anyway. |
| **Baud outside the DTM's range.** The DTM locks between `16·f_clk/AB_BREAK_CLKS` and `f_clk/16`. | Pick a rate inside it (`-v` shows which rate locked). |
| **Break too short for a slow DTM clock** (`f_clk` below ~35 MHz with the default `AB_BREAK_CLKS`), so a stuck DTM is never re-armed. | Lower `--break-baud` (150 gives a 60 ms break): the break must last longer than `AB_BREAK_CLKS/f_clk`. |
| Genuinely dead physical path. | Bisect with `diagnostics/uart_diag.py` (below). |

### Bisecting a dead UART link — `diagnostics/uart_diag.py`

Run with no flags first for the full layered check (adapter → auto-baud → DM/SBA,
each with PASS/FAIL + a fix hint). If the link is totally dead, three deeper modes
narrow "adapter vs wiring vs DTM":

```bash
python diagnostics/uart_diag.py                  # full check: detect adapter, handshake, dmstatus
python diagnostics/uart_diag.py --loopback       # jumper adapter TX↔RX -> proves host+adapter+cable
python diagnostics/uart_diag.py --sniff 3        # send 0x80, print anything that comes back (for 3 s)
python diagnostics/uart_diag.py --scan           # try 0x80 across bauds; which echoes?
```

- **loopback** with the adapter's own TX jumpered to its own RX proves the whole
  host side. If *that* fails, it's the adapter/cable/driver — not the board.
- **sniff** total silence → nothing is reaching you (TX wiring, DEBUG_EN, wrong
  transport). Any bytes at all → the DTM's TX path works; suspect the RX
  direction or framing.

---

## I2C: "NACK / no device / bus error"

The DTM didn't acknowledge its I2C address.

| Cause | Fix |
|-------|-----|
| **Wrong target address.** | Match `--i2c-addr` to the DTM's `I2C_ADDR` (on `arv_dtm`; the IP default and the tool default are both `0x30`). |
| **SCL too fast for the DTM clock.** | `1000k` needs the DTM clock at 40 MHz or more (`f_clk ≥ 40·f_SCL`); use `--i2c-speed 400k`. |
| **Missing pull-ups.** Neither the FT232H breakout nor most setups include them. | Add pull-ups on **SCL and SDA** to your I/O voltage (e.g. 3V3). |
| **SCL/SDA swapped** or no common ground. | Recheck wiring (SDA is D1+D2 tied on an FT232H). |
| **Wrong build.** | Confirm `DTM_TYPE=2`. |
| Adapter not opened. | For FT232H, see the libusb notes below. |

---

## JTAG: bad IDCODE or stuck busy

- **`IDCODE=0x00000000` or `0xFFFFFFFF`, or LSB=0** → the scan chain is dead, the
  bit order is wrong, or nothing's connected. Check **TCK/TDI/TDO/TMS** wiring (see
  [adapters.md](adapters.md#as-jtag-mpsse)), TRST, common ground, and `DTM_TYPE=0`.
  IDCODE is a *liveness* check, not a value match (it's parameterizable).
- **"DMI … stuck busy"** → the CDC handshake isn't settling. Lower the TCK
  frequency. `diagnostics/jtag_diag.py` deliberately exercises the busy→`dmireset`
  recovery so you can see it working.

---

## GDB/IDE: "Ignoring packet error" — the session desynchronised

```
Ignoring packet error, continuing...
warning: unrecognized item "timeout" in "qSupported" response
"monitor" command not supported by this target.
```

All one failure: GDB is matching replies to the wrong requests. That `timeout`
is `arvern-gdbserver`'s own `E.timeout waiting for …` being parsed as the
`qSupported` answer, and "monitor not supported" is a downstream symptom, not a
missing feature.

**Cause.** GDB's default `remotetimeout` is **2 s**. A packet that chains several
DM waits — `monitor reset`, or halting a hart idling in `wfi` — can exceed it.
GDB abandons the request, the server's late reply lands against the *next* one,
and every reply after is off by one. It never recovers.

**Fix.** Raise the timeout before connecting:

```
set remotetimeout 30
```

The reference board's
[`arvern.gdbinit`](https://github.com/Arvern-Silicon/arvern-soc/blob/main/fpga/alteral_de0_nano_soc/debug/arvern.gdbinit)
(arvern-soc, DE0-Nano-SoC, whose default build is JTAG: `DTM_TYPE=0`, with
`PMP_NR=4`) already does this, but an IDE that does not source it (a
CLion "GDB Remote Debug" configuration, for instance) runs with the stock 2 s —
put the line in `~/.gdbinit`, which applies to `riscv-none-elf-gdb` everywhere.
Then restart **both** the server and the debug session.

**Confirming it is not the server.** `diagnostics/rsp_diag.py` replays a full
attach handshake over raw TCP — no GDB, no IDE — and prints every packet with
timing, so a stall shows up as the exact packet that got no answer:

```bash
python diagnostics/rsp_diag.py --run   # close the IDE first: one client at a time
```

`--run` also resumes the core, which distinguishes "the server cannot start the
firmware" from "the IDE never asked it to". It flags any reply slower than 1 s
as well, since that is what pushes a packet past GDB's 2 s `remotetimeout`.

## Adapter & driver problems

### Port not auto-detected / wrong port

Omitting `-p` picks the sole USB serial port. With several attached, the tools
list the candidates — pass `-p <port>` explicitly (`/dev/cu.*`, `/dev/ttyUSB*`,
`COMx`).

### USB-ISS not detected

The diagnostic's `ISS_VERSION` step didn't return the module id `0x07`. It's not in
serial mode, the wrong device is selected, or it's a non-USB-ISS device on that
port. Run `diagnostics/i2c_diag.py --adapter usb-iss` (or `uart_diag.py --adapter
usb-iss`) to see which layer fails.

### FT232H: "No USB device matches URL" / can't claim the device

MPSSE (I2C/JTAG) uses **libusb**, not a COM port:

- **Linux** — add a `udev` rule for the FTDI VID (`0403`), for example
  `SUBSYSTEM=="usb", ATTR{idVendor}=="0403", MODE="0666"` in
  `/etc/udev/rules.d/11-ftdi.rules`; then `sudo udevadm control --reload-rules`
  and replug.
- **macOS** — install libusb with Homebrew (`brew install libusb`) if it is not
  already present.
- **Windows** — install **WinUSB/libusbK** via [Zadig](https://zadig.akeo.ie/).
  Note this *removes* the COM port, so you can't use the same chip as UART until
  you revert the driver.
- **"another process holds the device"** — close any serial monitor / other tool
  using it (including a stale VCP claim).
- Pass `-p ftdi://ftdi:232h/1` (or a serial-numbered URL) if several FTDIs are
  present.

### "FTDI fast mode unavailable … using standard driver"

Not an error — the tool couldn't claim the FTDI over libusb (missing `[ftdi]`
extra, or no libusb access) and fell back to the slower standard driver. Install
`pip install '.[ftdi]'` and fix libusb access to get the ~1 ms latency path.

---

## GUI / gdbserver

- **Failed connect shows a red dot + "connection failed"** in minidebug — read the
  log line under it; it's the same message the CLI would print. Fix the underlying
  cause above, then Connect again.
- **A fix didn't take effect** — restart `arvern-gdbserver` / minidebug;
  `which arvern-gdbserver` must point at the environment you installed into.
- **`arvern-gdbserver` starts headless instead of opening its GUI** — the `[gui]`
  extra (PySide6) is not installed: `pip install '.[gui]'` in the arvern-tools
  checkout.

---

## Runtime errors (link is up, an op failed)

| Message | Meaning | Fix |
|---------|---------|-----|
| `hart is unavailable and held in reset (ndmreset=1)` | the hart is stuck in reset | clear `ndmreset` / power-cycle; check the reset strap |
| `abstract … busy stuck` / `cmderr=…` | an abstract (register/CSR) command didn't complete | usually the hart isn't halted — `halt` first; raise `--timeout` on a slow link |
| `SBA idle (sbbusy)` / `sbbusyerror` | a memory (SBA) access overran | slow the transport, or check the target address is mapped |
| short / timeout response | the link lost sync mid-transaction | reconnect (UART re-arms via a break automatically); check for noise at high baud |

---

## Which diagnostic for which problem

One tool per interface; each auto-detects the adapter (override with `--adapter`).

| Adapter / link | Diagnostic |
|----------------|-------|
| UART — plain serial / FTDI | `diagnostics/uart_diag.py` |
| UART — USB-ISS (serial mode) | `diagnostics/uart_diag.py --adapter usb-iss` |
| I2C — USB-ISS | `diagnostics/i2c_diag.py --adapter usb-iss` |
| I2C — FT232H | `diagnostics/i2c_diag.py --adapter ft232h` |
| JTAG — FT232H | `diagnostics/jtag_diag.py` |
| cJTAG — J-Link | none in arvern-tools: use the J-Link software (Ozone / J-Link GDB Server) |

Each checks the link layer by layer (adapter → wire → DM), reporting PASS/FAIL and
a fix hint per step, and reads `dmstatus` at the end, which should match across
transports (a handy
cross-check).

One level up, when the *link* is fine but a GDB/IDE session misbehaves:

| Symptom | Diagnostic |
|---------|-------|
| IDE won't attach, hangs, or desyncs | `diagnostics/rsp_diag.py` — replays a GDB handshake against a running `arvern-gdbserver`, no IDE involved |

It answers the question a debugging session cannot: whether the server or the
client is at fault. Requires the server running and the IDE disconnected (one
client at a time). Still stuck? Capture `-vv` / diagnostic output and the wiring, and
open an issue.
