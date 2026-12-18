<p align="center">
  <img src="images/aRVern_light.png" alt="aRVern" width="180">
</p>

# Troubleshooting

Symptoms, causes and fixes. Most connection failures have one of three causes:
**the adapter does not match the synthesised transport**, **the wiring is wrong**,
or **a driver is not installed**. Follow the page from the top.

## First checks

1. **Check `DTM_TYPE`.** The chip is built for one transport; the host must match
   it (see [concepts.md](concepts.md)). `--transport uart` against an I2C build, or
   a USB-ISS opened as a COM port (`--adapter generic`, or the **UART** entry of the
   GUIs), cannot connect. A cJTAG build (`DTM_TYPE=3`) is not
   driven by these tools: use a J-Link in its cJTAG mode
   (see [adapters.md](adapters.md#j-link-cjtag)).
2. **See the raw bytes.** `-vv` logs the raw frames on UART links (direct serial and
   USB-ISS serial mode); on I2C and JTAG it logs link setup only. `--trace` on the
   gdbserver logs the GDB↔server packets:
   ```bash
   arvern-cli -vv info
   arvern-gdbserver --cli --trace
   ```
3. **Run the adapter's diagnostic.** Each adapter has a diagnostic script that tests
   the link without the tools and prints the raw frames: see the table at the end of
   this page.

---

## "auto-baud handshake failed (no 0x80 echo)" — UART

The DTM never echoed the `0x80` sync char. Causes, most likely first:

| Cause | Fix |
|-------|-----|
| **Wrong transport or adapter.** A **USB-ISS** opened as a plain serial port, or an I2C or JTAG build. | A USB-ISS must be driven in its serial mode: the default `--adapter auto` does this, as does `--adapter usb-iss` or the GUIs' **UART (USB-ISS)** item. With `--adapter generic`, or the GUIs' plain **UART** item, the tool writes to its raw COM port and gets no echo. Confirm `DTM_TYPE=1`. |
| **TX/RX swapped**, or no common ground. | Host **TX → DTM RX**, host **RX ← DTM TX**, shared **GND**. When in doubt, swap TX/RX and retry. |
| **Debug interface disabled** in the build (`DEBUG_EN=0`). | Re-synthesise with the debug interface enabled. |
| **Baud too high for a USB-ISS.** About 500 000 and above is unreliable in serial mode. | Use `-b 400000` or lower. |
| **Baud outside the DTM's range.** The DTM locks between `16·f_clk/AB_BREAK_CLKS` and `f_clk/16`. | Pick a rate inside it (`-v` shows which rate locked). |
| **Break too short for a slow DTM clock** (`f_clk` below ~35 MHz with the default `AB_BREAK_CLKS`; the Tang Console 138K, at 33.854 MHz, is one), so a stuck DTM is never re-armed. | Lower `--break-baud` (150 gives a 60 ms break): the break must last longer than `AB_BREAK_CLKS/f_clk`. |
| No signal on the physical path. | Isolate the fault with `diagnostics/uart_diag.py` (below). |

### Bisecting a dead UART link — `diagnostics/uart_diag.py`

Run it without flags first: it checks each layer (adapter → auto-baud → DM/SBA),
with PASS or FAIL and a hint for each. If nothing answers, three modes separate the
adapter, the wiring and the DTM:

```bash
python diagnostics/uart_diag.py                  # full check: detect adapter, handshake, dmstatus
python diagnostics/uart_diag.py --loopback       # jumper adapter TX↔RX -> proves host+adapter+cable
python diagnostics/uart_diag.py --sniff 3        # send 0x80, print anything that comes back (for 3 s)
python diagnostics/uart_diag.py --scan           # try 0x80 across bauds; which echoes?
```

- **`--loopback`**, with the adapter's TX wired to its own RX, tests the whole host
  side. If it fails, the fault is in the adapter, the cable or the driver, not in the
  board.
- **`--sniff`**: if nothing comes back, nothing reaches the host (TX wiring,
  `DEBUG_EN`, wrong transport). If any byte comes back, the DTM's TX path works:
  suspect the RX direction or the framing.

---

## I2C: "NACK / no device / bus error"

The DTM did not acknowledge its I2C address.

| Cause | Fix |
|-------|-----|
| **Wrong target address.** | Match `--i2c-addr` to the DTM's `I2C_ADDR` (on `arv_dtm`; the IP default and the tool default are both `0x30`). |
| **SCL too fast for the DTM clock.** | `1000k` needs the DTM clock at 40 MHz or more (`f_clk ≥ 40·f_SCL`); use `--i2c-speed 400k`. |
| **Missing pull-ups.** The FT232H breakout has none. | Add pull-ups on **SCL and SDA** to your I/O voltage (e.g. 3V3). |
| **SCL/SDA swapped** or no common ground. | Recheck wiring (SDA is D1+D2 tied on an FT232H). |
| **FT232H: missing D7–D0 jumper.** Clock stretching senses SCL on D7. | Jumper D7 (ADBUS7) to D0 (SCL). Without it the DTM's clock stretching is not seen and reads are corrupted. |
| **Wrong build.** | Confirm `DTM_TYPE=2`. |
| Adapter not opened. | For FT232H, see the libusb notes below. |

---

## JTAG: bad IDCODE or stuck busy

- **`IDCODE=0x00000000` or `0xFFFFFFFF`, or LSB=0** : the scan chain does not respond,
  the bit order is wrong, or nothing is connected. Check **TCK/TDI/TDO/TMS** wiring (see
  [adapters.md](adapters.md#as-jtag-mpsse)), TRST, common ground, and `DTM_TYPE=0`.
  The IDCODE test checks that the chain responds, not a particular value: the IDCODE
  is a build parameter.
- **"DMI … stuck busy"**: the DTM's clock-domain crossing does not complete in time.
  Lower the TCK frequency. `diagnostics/jtag_diag.py` forces a busy → `dmireset`
  recovery, which shows whether the recovery works.

---

## GDB/IDE: "Ignoring packet error" — the session desynchronised

```
Ignoring packet error, continuing...
warning: unrecognized item "timeout" in "qSupported" response
"monitor" command not supported by this target.
```

These three messages are one failure: GDB matches replies to the wrong requests.
The `timeout` item is `arvern-gdbserver`'s `E.timeout waiting for …` reply, parsed
as the `qSupported` answer; "monitor not supported" is a consequence, not a missing
feature.

**Cause.** GDB's default `remotetimeout` is **2 s**. A packet that needs several
Debug Module waits (`monitor reset`, or halting a hart idle in `wfi`) can exceed it.
GDB abandons the request, the server's late reply is taken as the answer to the next
one, and every later reply is off by one. The session does not recover.

**Fix.** Raise the timeout before connecting:

```
set remotetimeout 30
```

The
[`arvern.gdbinit`](https://github.com/Arvern-Silicon/arvern-soc/blob/main/fpga/alteral_de0_nano_soc/debug/arvern.gdbinit)
of the DE0-Nano-SoC example in `arvern-soc` sets it. An IDE that does not source that
file (a CLion *GDB Remote Debug* configuration, for instance) keeps the 2 s default:
put the line in `~/.gdbinit`, which applies to every `riscv-none-elf-gdb` session.
Then restart **both** the server and the debug session.

**Confirming it is not the server.** `diagnostics/rsp_diag.py` replays an
attach handshake over TCP, without GDB or an IDE, and prints every packet with its
timing: a stall appears as the packet that got no answer:

```bash
python diagnostics/rsp_diag.py --run   # close the IDE first: one client at a time
```

`--run` also resumes the core, which distinguishes "the server cannot start the
firmware" from "the IDE never asked it to". It also flags any reply slower than
1 s: such replies are the ones that exceed GDB's 2 s `remotetimeout`.

## Adapter & driver problems

### Port not auto-detected / wrong port

Omitting `-p` picks the sole USB serial port. With several attached, the tools
list the candidates — pass `-p <port>` explicitly (`/dev/cu.*`, `/dev/ttyUSB*`,
`COMx`).

### USB-ISS not detected

The diagnostic's `ISS_VERSION` step did not return the module ID `0x07`: the
wrong device is selected, or the device on that port is not a USB-ISS. The USB-ISS
answers `ISS_VERSION` in every operating mode, and its reply also carries the current
mode. Run `diagnostics/i2c_diag.py --adapter usb-iss` (or `uart_diag.py --adapter
usb-iss`) to see which layer fails.

### FT232H: cannot claim the device

pyftdi reports `No USB device matches URL`, or the device cannot be claimed.
MPSSE (I2C/JTAG) uses **libusb**, not a COM port. Set up libusb access as described
under *Driver setup, once per OS* in [adapters.md](adapters.md): a `udev` rule on
Linux, Homebrew's libusb on macOS, the WinUSB driver (Zadig) on Windows. Then:

- **`Resource busy`** (libusb's `LIBUSB_ERROR_BUSY`, raised through pyusb): another
  process holds the device. Close any serial monitor / other tool using it
  (including a stale VCP claim).
- Pass `-p ftdi://ftdi:232h/1` (or a serial-numbered URL) if several FTDIs are
  present.

### "FTDI fast mode unavailable … using standard driver"

Not an error: the tool could not open the FTDI chip through libusb (missing
`[ftdi]` extra, or no libusb access) and uses the slower standard driver. Run
`pip install '.[ftdi]'` and set up libusb access to get the 1 ms latency timer.

---

## GUI / gdbserver

- **minidebug shows a red dot and "connection failed"**: the log line under it is
  the message the command-line tools print. Fix the cause (sections above), then
  click **Connect** again.
- **A fix does not take effect** — restart `arvern-gdbserver` / minidebug;
  `which arvern-gdbserver` must point at the environment you installed into.
- **`arvern-gdbserver` starts headless instead of opening its GUI** — the `[gui]`
  extra (PySide6) is not installed: `pip install '.[gui]'` in the arvern-tools
  checkout.

## Caches and the debugger

With [`arv_icache` / `arv_dcache`](https://arvern-silicon.com/docs/ips/arv_cache/)
on the core's buses, debugger memory accesses (system bus access) stay coherent
without any cache maintenance from the tools:

- The D-cache serves debugger reads and writes without allocating. A read that hits
  returns the cached line, including data a write-back cache has not written to
  memory yet. A write that hits updates the line and also goes to memory.
- The D-cache reports every debugger store to the I-cache, which drops the line it
  touches. A loaded image or a software breakpoint is therefore fetched from memory, with
  no `fence.i`.

If a loaded program, a software breakpoint or a patched instruction seems to be
ignored by the core in cached memory:

- **The SoC wiring.** The D-cache's `SNOOP_HMASTER` / `SNOOP_HMASTER_MASK` must match
  the `HMASTER` that debugger accesses carry on the data bus (the core's
  `data_hmaster_o`, tagged by the interconnect). With a mismatch, debugger stores are
  treated as ordinary stores and the I-cache is not told about them. The default
  `4'h9` matches the arvern-soc interconnect (data port, debugger tag on bit 3).
- **The uncached alias.** Writes through the uncached alias (the `UC_ALIAS_BIT`
  mapping, `0x5000_0000` on the Tang Console 138K) bypass the D-cache, so neither
  cache sees them. Load and patch code at its cached address, as linked.
- **Cache turned off by the firmware.** While a cache is off, stores do not update
  lines it still holds. The firmware must invalidate before turning it back on (the
  rule of the cache documentation applies to debugger stores too).

Cache activity can make one memory access take longer: a line fill, a maintenance
walk, or the write-back that follows a hart reset holds the bus. The tools wait for
`sbbusy` to clear and redo a block transfer in a slower mode if needed. If the
`SBA access … never completed` error appears, the bus is stuck rather than slow.

---

## Runtime errors

| Message | Meaning | Fix |
|---------|---------|-----|
| `hart is unavailable and held in reset (ndmreset=1)` | the hart is stuck in reset | clear `ndmreset` / power-cycle; check the reset strap |
| `abstract … busy stuck` / `cmderr=…` | an abstract (register/CSR) command did not complete | usually the hart is not halted — `halt` first; raise `--timeout` on a slow link |
| `SBA idle (sbbusy)` / `sbbusyerror` | a memory (SBA) access overran | slow the transport, or check the target address is mapped |
| short / timeout response | the link lost sync mid-transaction | reconnect (UART re-arms via a break automatically); check for noise at high baud |

---

## Which diagnostic for which problem

One script per interface; each detects the adapter (override with `--adapter`).

| Adapter / link | Diagnostic |
|----------------|-------|
| UART — plain serial / FTDI | `diagnostics/uart_diag.py` |
| UART — USB-ISS (serial mode) | `diagnostics/uart_diag.py --adapter usb-iss` |
| I2C — USB-ISS | `diagnostics/i2c_diag.py --adapter usb-iss` |
| I2C — FT232H | `diagnostics/i2c_diag.py --adapter ft232h` |
| JTAG — FT232H | `diagnostics/jtag_diag.py` |
| cJTAG — J-Link | none in arvern-tools: use the J-Link software (Ozone / J-Link GDB Server) |

Each checks the link layer by layer (adapter → wire → DM), with PASS or FAIL and a
hint per step, and ends by reading `dmstatus`, whose value is the same over every
transport.

When the link works but a GDB or IDE session does not:

| Symptom | Diagnostic |
|---------|-------|
| IDE does not attach, hangs, or desyncs | `diagnostics/rsp_diag.py` — replays a GDB handshake against a running `arvern-gdbserver`, no IDE involved |

It shows whether the server or the client is at fault. It needs the server running
and the IDE disconnected (one client at a time).

If the problem remains, open an issue with the `-vv` or diagnostic output and a
description of the wiring.
