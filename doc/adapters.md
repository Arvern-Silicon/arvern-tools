<p align="center">
  <img src="images/aRVern_light.png" alt="aRVern" width="180">
</p>

# Adapters — wiring, drivers, and selection

`arvern-tools` drives the aRVern DTM through an ordinary USB adapter. This page
covers every supported one: what it drives, how to wire it, the host-side driver
setup, how to select it in the tools, and how to bring it up.

**Before anything else:** the chip is synthesized for *one* transport
(`DTM_TYPE`), and your adapter must match it. If you haven't, read
**[concepts.md](concepts.md)** first.

## Choosing an adapter

| You want… | Use | Because |
|-----------|-----|---------|
| The cheapest, simplest link | **Generic USB-UART** (FT232R / CP210x) | 3 wires, plug-and-play, no special drivers |
| One dongle for UART *and* I2C, snappy stepping | **USB-ISS** | low USB latency (great interactive feel); serves both serial DTMs |
| One board for UART, I2C *and* JTAG | **FT232H** | UART + I2C + JTAG over MPSSE; USB High-Speed |
| Stock/professional JTAG tooling | **OpenOCD** (any probe it supports) or a **J-Link** | standard RISC-V JTAG DTM → no custom host code |
| A cJTAG (2-pin, `DTM_TYPE=3`) build | **J-Link** in its cJTAG mode | the probe drives IEEE 1149.7 OScan1; arvern-tools does not drive cJTAG |

Which host software drives each transport:

| Transport (`DTM_TYPE`) | Host tools |
|---|---|
| JTAG (`0`) | OpenOCD (any adapter), J-Link, or arvern-tools (FT232H) |
| UART (`1`) | arvern-tools |
| I2C (`2`) | arvern-tools |
| cJTAG (`3`) | a J-Link in its cJTAG mode (SEGGER Ozone: select cJTAG as the target interface when connecting; or J-Link GDB Server). OpenOCD over cJTAG is not validated; cJTAG support in arvern-tools is planned |

Two rules of thumb:

- **Interactive debug is latency-bound.** A low-latency USB device (USB-ISS,
  FT232H High-Speed) feels much snappier than a Full-Speed FTDI VCP, *regardless
  of baud*. Don't chase baud/clock rate for stepping.
- **Match the transport to what you need.** UART is the easiest to wire; I2C/JTAG
  need a specific adapter and a matching DTM build.

## Selecting the adapter (`--adapter`)

Every command-line tool takes one `--adapter` flag, defaulting to **`auto`** (the
GUIs fold the adapter into their link dropdown, and `--adapter` pre-selects it):

- **`auto`** (default) — *detects* the connected adapter from its USB id
  (USB-ISS `04d8:ffee`, FTDI `0403`, FT232H `0403:6014`), non-intrusively, and
  picks the bridge that can drive your `--transport`. So most of the time you just
  name the transport (`--transport i2c`, `--transport jtag`, …) and leave the
  adapter to detection. If nothing suitable is connected, or two candidates are
  (e.g. a USB-ISS *and* an FT232H for I2C), it errors and asks you to pick.
- **`generic` / `usb-iss` / `ft232h`** — force a specific bridge (skips
  detection). `generic` is any plain USB-serial adapter (FTDI, CP210x, CH340…);
  FTDI chips still get fast mode automatically within it (`--slow` disables it;
  the gdbserver GUI has a **Fast** checkbox).
  Handy to disambiguate, or to be explicit in a Makefile/script.

`auto` identifies the *adapter*; it can't know the chip's synthesized `DTM_TYPE`,
so **`--transport` still has to match your build** (see [concepts.md](concepts.md)).
Not every adapter can drive every transport — an impossible pair (e.g. `--transport
jtag --adapter usb-iss`) is rejected with a clear message.

## Driver setup, once per OS

Two kinds of USB backend show up below:

- **VCP (virtual COM port)** — the adapter appears as a serial device
  (`/dev/cu.*`, `/dev/ttyUSB*`, `COMx`). Used by: generic USB-UART, and the
  **USB-ISS** (both its I2C and serial modes ride a CDC serial port). Works out of
  the box everywhere; install the vendor VCP driver if the OS doesn't ship one.
- **libusb (MPSSE)** — the **FT232H** in I2C/JTAG mode is claimed directly over
  libusb by pyftdi, *not* as a COM port.

| OS | VCP (UART, USB-ISS) | libusb (FT232H MPSSE) |
|----|---------------------|------------------------|
| **macOS** | out of the box | install libusb with Homebrew (`brew install libusb`) if it is not already present |
| **Linux** | out of the box (add your user to `dialout`) | add a `udev` rule granting access to the FTDI VID (`0403`), see below |
| **Windows** | vendor VCP driver | replace the driver with **WinUSB/libusbK** via [Zadig](https://zadig.akeo.ie/) — note this *removes* the COM port |

> On Windows the FT232H can be a COM port **or** a libusb MPSSE device, not both.
> Zadig it to WinUSB for I2C/JTAG; revert to the VCP driver to use it as UART.

A Linux `udev` rule for the FTDI chips, saved as `/etc/udev/rules.d/11-ftdi.rules`:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="0403", MODE="0666"
```

then run `sudo udevadm control --reload-rules` and replug the adapter.

**Check the adapter's I/O voltage before wiring.** Some USB-UART boards and dongles
default to 5 V I/O, which can damage FPGA or ASIC pins: set the adapter to the
target's I/O level (typically 3.3 V) first.

---

## Generic USB-UART (FT232R, CP210x, CH340, …)

<img src="images/ftdi.png" alt="A generic FTDI USB-UART adapter board" width="320">

The default, and the easiest. Drives the **UART DTM (`DTM_TYPE=1`)**.

**Wiring** — a 3-wire link (plus optional break line): connect to your board's DTM
UART pins (see your board pinout).

```
  adapter TX  ──►  DTM RX
  adapter RX  ◄──  DTM TX
  adapter GND ───  DTM GND
```

**Select it**

```bash
arvern-cli info                       # auto-detects the sole USB serial port
arvern-loader fw.elf -b 1000000       # -b sets the host baud (DTM auto-measures it)
arvern-gdbserver --cli --transport uart
```

`--transport uart` is the default, so you can omit it. Pass `-p <port>` to pick a
specific device when several are attached.

**FTDI fast mode.** For **FTDI** chips only, the tools use `pyftdi` (libusb) to
drop the chip's latency timer to ~1 ms — much better interactive feel than the
stock VCP driver's ~16 ms. It engages automatically when `pyftdi` is installed
(the `[ftdi]` extra) and the port is an FTDI; `--slow` (on every command-line
tool, or the gdbserver GUI's **Fast** checkbox) forces the standard driver.

**Bring-up / diagnostics.** If the link won't come up, `diagnostics/uart_diag.py`
auto-detects the adapter and checks each layer (adapter → auto-baud → DM/SBA) with
PASS/FAIL and a fix hint; it also reports whether FTDI fast mode is available. For a
totally dead link, `--loopback` / `--sniff` / `--scan` bisect the adapter, wiring,
and DTM at the byte level.

**Gotcha.** On macOS the FT232R is USB *Full-Speed*, with a ~6 ms fixed
per-round-trip latency that fast mode can't remove — fine for loading, but a
USB-ISS or FT232H feels noticeably snappier for stepping.

---

## USB-ISS (Devantech / Robot Electronics)

<img src="images/usb-iss.png" alt="The Devantech USB-ISS adapter" width="320">

A CDC-ACM USB adapter with a byte-command protocol. **One dongle drives two
transports:** I2C (`DTM_TYPE=2`) and — in its *serial* mode — UART (`DTM_TYPE=1`).
Its low USB round-trip latency makes interactive debug feel great.

### As I2C

**Wiring** — connect the USB-ISS I2C pins to the DTM's I2C pins, with pull-ups to
your I/O voltage:

```
  USB-ISS SCL ───  DTM SCL   (+ pull-up to 3V3)
  USB-ISS SDA ───  DTM SDA   (+ pull-up to 3V3)
  USB-ISS GND ───  DTM GND
```

**Select it**

```bash
arvern-cli --transport i2c info
arvern-loader --transport i2c --i2c-addr 0x30 --i2c-speed 1000k fw.elf
```

- `--i2c-addr` — the DTM's 7-bit I2C target address (`I2C_ADDR` on `arv_dtm`;
  the IP default and the tool default are both `0x30`).
- `--i2c-speed` — SCL clock: `100k` / `400k` / `1000k`. The DTM clock-stretches
  during each read; `1000k` needs the DTM clock at 40 MHz or more
  (`f_clk ≥ 40·f_SCL`), otherwise use `400k`. Within that, pick the fastest your
  wiring is reliable at.

**Bring-up:** `diagnostics/i2c_diag.py --adapter usb-iss` (checks ISS_VERSION, the
DTM ACK, then `dmstatus` + an SBA read).

### As UART (serial mode)

The USB-ISS can also be a USB↔UART bridge. Its serial mode is a *command*
protocol, not a transparent COM port: the command-line tools detect the USB-ISS and
drive it correctly with the default `--adapter auto`, but `--adapter generic` (or
the GUIs' plain **UART** item) treats it as a raw COM port and the auto-baud
handshake fails. Pass `--adapter usb-iss` to force it when another serial adapter
is also plugged in.

**Wiring**

```
  USB-ISS I/O2 (Tx) ──►  DTM RX
  USB-ISS I/O1 (Rx) ◄──  DTM TX
  USB-ISS GND       ───  DTM GND
```

**Select it**

```bash
arvern-cli --transport uart --adapter usb-iss info
arvern-loader --transport uart --adapter usb-iss -b 400000 fw.elf
```

In the GUIs, pick **"UART (USB-ISS)"** in the transport dropdown.

**Bring-up:** `diagnostics/uart_diag.py --adapter usb-iss` — it confirms the
USB-ISS answers ISS_VERSION, brings the link up (serial-mode setup, break, `0x80`
auto-baud), then reads `dmstatus` + an SBA read.

**Gotchas.**
- **Keep the baud modest (≤ ~400 000).** Higher rates shrink the DTM auto-baud /
  USB-ISS bit-timing margin and become unreliable — and buy you nothing, since
  interactive debug is latency-bound, not baud-bound.
- Serial mode is **un-pipelined** (fire-then-poll), so bulk *loading* is a touch
  slower than a pipelined FTDI — but stepping is much snappier thanks to the low
  USB latency.

---

## FT232H (e.g. Adafruit FT232H breakout)

<img src="images/ft232h.jpeg" alt="An Adafruit FT232H breakout board" width="320">

An FTDI USB **High-Speed** multi-protocol chip (MPSSE). **One board drives three
transports:** UART (`DTM_TYPE=1`), I2C (`DTM_TYPE=2`), and JTAG (`DTM_TYPE=0`).
Needs the `[ftdi]` extra (`pyftdi`) and libusb access (see the driver table above).

MPSSE I2C/JTAG are addressed by a **pyftdi URL**, not a `/dev` path, so they need no
serial port: the default `ftdi://ftdi:232h/1` picks the first FT232H; pass
`-p ftdi://…` to choose another when several are attached.

### As UART

No new code — it's just another FTDI chip, so `--transport uart` drives it (with
fast mode). Being USB High-Speed, it should beat the FT232R on latency. Use the
VCP driver (revert Zadig on Windows).

### As I2C (MPSSE)

**Wiring** — the FT232H has no on-board pull-ups; add them.

```
  FT232H D0 (ADBUS0) ───  DTM SCL          (+ pull-up to 3V3)
  FT232H D1 + D2 tied ──  DTM SDA          (+ pull-up to 3V3)   (D1 drives, D2 senses)
  FT232H GND         ───  DTM GND
```

**Select it**

```bash
arvern-loader --transport i2c --adapter ft232h --i2c-speed 400k fw.elf
arvern-gdbserver --cli --transport i2c --adapter ft232h
```

In the GUIs, pick **"I2C (FT232H)"** in the link dropdown.

Clock stretching is enabled automatically (the DTM's read phase relies on it).

**Bring-up:** `diagnostics/i2c_diag.py --adapter ft232h` (opens the FT232H over
libusb/pyftdi, then the DTM ACK, `dmstatus`, and an SBA read).

### As JTAG (MPSSE)

Drives the standard RISC-V **JTAG DTM (`DTM_TYPE=0`)**.

**Wiring**

```
  FT232H D0 (ADBUS0) ──►  TCK
  FT232H D1 (ADBUS1) ──►  TDI
  FT232H D2 (ADBUS2) ◄──  TDO
  FT232H D3 (ADBUS3) ──►  TMS
  FT232H GND         ───  GND
```

`TRST` is not driven by arvern-tools: tie the DTM's `trst_n_i` high (a pull-up, or
the board's own); the TAP is reset through TMS.

**Select it**

```bash
arvern-cli --transport jtag info
arvern-loader --transport jtag fw.elf
```

In the GUIs, pick **"JTAG (FT232H)"** in the link dropdown. Default TCK is 1 MHz
(`--jtag-freq`). The transport does the full DMI-over-JTAG scan protocol
including the busy/`dmireset` recovery.

**Bring-up:** `diagnostics/jtag_diag.py` — it reads IDCODE (`0x080001F7` on the
DE0-Nano-SoC reference board, `0x000001F7` at the IP default) and
`dtmcs`, *deliberately forces* a busy→`dmireset` recover cycle, then brings the DM
up and does a `dmstatus` + SBA read you can cross-check against the same op over
I2C/UART.

**Gotchas.** libusb access is the usual first hurdle (udev on Linux, Zadig on
Windows). Remember the FT232H can't be a VCP and a libusb device at the same time
on Windows.

---

## J-Link / OpenOCD (JTAG)

<img src="images/jlink.jpg" alt="A SEGGER J-Link debug probe" width="240">

Because aRVern presents a **stock RISC-V Debug Spec JTAG DTM**, standard tooling
works with **no arvern-tools code at all** — you use OpenOCD (with any adapter it
supports) or the SEGGER J-Link GDB server directly against the `DTM_TYPE=0` build.
The DE0-Nano-SoC reference board builds the JTAG DTM by default (`DTM_TYPE=0`,
with `PMP_NR=4`).

**Wiring** (J-Link 20-pin → aRVern TAP). Give the J-Link a target-voltage
reference on `VTref` or it won't detect the target:

```
  J-Link VTref (pin 1)  ───  target 3V3     (voltage sense — required)
  J-Link TCK   (pin 9)  ──►  TCK
  J-Link TDI   (pin 5)  ──►  TDI
  J-Link TDO   (pin 13) ◄──  TDO
  J-Link TMS   (pin 7)  ──►  TMS
  J-Link nTRST (pin 3)  ──►  TRST            (optional)
  J-Link GND   (pin 4)  ───  GND
```

**Config** — save as `arvern-jlink.cfg` (frozen-hart, no program buffer → memory
goes through System Bus Access):

```tcl
adapter driver jlink            ;# older OpenOCD: "interface jlink"
transport select jtag
adapter speed 1000              ;# kHz — start slow, raise once stable
reset_config none               ;# no SRST/TRST wired -> reset via the DM's ndmreset

set _CHIPNAME arvern
# aRVern's JTAG DTM: 5-bit IR. The IDCODE is a build parameter and a mismatch only
# warns: 0x080001F7 is the DE0-Nano-SoC reference board, 0x000001F7 the IP default.
jtag newtap $_CHIPNAME cpu -irlen 5 -expected-id 0x080001F7
target create $_CHIPNAME.cpu riscv -chain-position $_CHIPNAME.cpu
# Halt on GDB attach (an IDE cannot insert breakpoints into a running hart) and
# resume on detach.
$_CHIPNAME.cpu configure -event gdb-attach { halt }
$_CHIPNAME.cpu configure -event gdb-detach { resume }
riscv set_mem_access sysbus     ;# route memory over SBA (no program buffer)

init
halt
```

The reference version of this configuration, with notes on each line, is in the
[JTAG DTM documentation](https://github.com/Arvern-Silicon/arvern-ips/blob/main/arv_dtm/doc/arv_dtm_jtag.md#openocd);
the IDCODE layout is described in
[`arv_dtm.md`](https://github.com/Arvern-Silicon/arvern-ips/blob/main/arv_dtm/doc/arv_dtm.md).

**Then debug with GDB:**

```bash
openocd -f arvern-jlink.cfg                 # terminal 1: debug server (gdb port :3333)

riscv-none-elf-gdb fw.elf                   # terminal 2
(gdb) target extended-remote :3333
(gdb) load
(gdb) break main
(gdb) continue
```

On this path OpenOCD **is** the gateway — `arvern-gdbserver` and the arvern-tools
JTAG transport aren't involved. It's the "professional" option when you already
have a J-Link and want stock flows; the FT232H path above is the low-cost
equivalent driven by `arvern-tools` directly. (The same `.cfg` works with any
OpenOCD-supported JTAG probe — swap only the `adapter driver` line; an FT232H, for
instance, uses the `ftdi` driver.)

**Heads-up.** This J-Link file is a template built from that reference
configuration. OpenOCD prints the IDCODE it reads at startup (with an FT232H,
`diagnostics/jtag_diag.py` reads it too): set `-expected-id` to it, though a
mismatch only warns.

---

## J-Link (cJTAG)

A `DTM_TYPE=3` build exposes the two-pin **cJTAG** (IEEE 1149.7 OScan1) DTM.
arvern-tools does not drive it (support is planned); use a **J-Link in its cJTAG
mode**:

- **SEGGER Ozone** — select **cJTAG** as the target interface when connecting.
- **J-Link GDB Server** — then debug with GDB or an IDE as with any GDB server.

OpenOCD over cJTAG is not validated. Wiring (VTref, TMSC to the TMS pin, TCKC to the
TCK pin, GND), the bus keeper TMSC needs, the TCKC frequency range and the expected
IDCODE are in the
[cJTAG DTM documentation](https://github.com/Arvern-Silicon/arvern-ips/blob/main/arv_dtm/doc/arv_dtm_cjtag.md#bring-up-with-a-j-link).

---

## Quick reference

| Adapter | `DTM_TYPE` | Transport | Backend | Host selection | Diagnostic |
|---------|:---------:|-----------|---------|----------------|-------|
| USB-UART (FT232R/CP210x) | 1 | UART | VCP (+pyftdi fast for FTDI) | `--transport uart` | `uart_diag.py` |
| USB-ISS | 2 | I2C | CDC serial | `--transport i2c` | `i2c_diag.py --adapter usb-iss` |
| USB-ISS | 1 | UART | CDC serial | `--transport uart --adapter usb-iss` | `uart_diag.py --adapter usb-iss` |
| FT232H | 1 | UART | VCP / pyftdi | `--transport uart` | `uart_diag.py` |
| FT232H | 2 | I2C | libusb MPSSE | `--transport i2c --adapter ft232h` | `i2c_diag.py --adapter ft232h` |
| FT232H | 0 | JTAG | libusb MPSSE | `--transport jtag` | `jtag_diag.py` |
| J-Link, or any OpenOCD probe | 0 | JTAG | OpenOCD / J-Link GDB Server | *(external, stock RISC-V DTM)* | — |
| J-Link | 3 | cJTAG | J-Link cJTAG mode (Ozone / J-Link GDB Server) | *(external)* | — |
