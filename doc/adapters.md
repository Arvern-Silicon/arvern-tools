<p align="center">
  <img src="images/aRVern_light.png" alt="aRVern" width="180">
</p>

# Adapters — wiring, drivers, and selection

`arvern-tools` drives the aRVern DTM through a USB adapter. For each supported
adapter, this page gives the transports it drives, the wiring, the host driver
set-up, the selection flags and the bring-up check.

The chip is synthesised for **one** transport (`DTM_TYPE`), and the adapter must
match it: see **[concepts.md](concepts.md)**.

## Choosing an adapter

| You want… | Use | Because |
|-----------|-----|---------|
| The cheapest, simplest link | **Generic USB-UART** (FT232R / CP210x) | 3 wires, no driver to install |
| One adapter for UART and I2C, fast stepping | **USB-ISS** | low USB latency; serves both serial DTMs |
| One board for UART, I2C *and* JTAG | **FT232H** | UART + I2C + JTAG over MPSSE; USB High-Speed |
| Standard JTAG tools | **OpenOCD** (any probe it supports) or a **J-Link** | the JTAG DTM is the standard RISC-V one |
| A cJTAG (2-pin, `DTM_TYPE=3`) build | **J-Link** in its cJTAG mode | the probe drives IEEE 1149.7 OScan1; arvern-tools does not drive cJTAG |

For stepping, prefer a low-latency USB device (USB-ISS, FT232H) to a Full-Speed FTDI
serial port, whatever the baud rate: [concepts.md](concepts.md) explains why.

## Selecting the adapter (`--adapter`)

Every command-line tool takes an `--adapter` flag. In the GUIs the adapter is part of
the link drop-down list, which `--adapter` pre-selects.

- **`auto`** (default): detects the connected adapter from its USB ID (USB-ISS
  `04d8:ffee`, FTDI `0403`, FT232H `0403:6014`), without sending anything to it, and selects
  the one that can drive the `--transport`. Naming the transport is therefore
  usually enough. If no suitable adapter is connected, or two are (for example a
  USB-ISS and an FT232H for I2C), the tool stops and asks for `--adapter`.
- **`generic` / `usb-iss` / `ft232h`**: force an adapter and skip detection, when
  several adapters are connected or to be explicit in a Makefile or script.
  `generic` is any USB-serial adapter (FTDI, CP210x, CH340…); FTDI chips still get
  fast mode with it (see *FTDI fast mode* below).

`auto` identifies the adapter, not the chip's `DTM_TYPE`: **`--transport` must still
match the build**. An adapter/transport pair that cannot work (for example
`--transport jtag --adapter usb-iss`) is rejected.

## Driver setup, once per OS

The adapters use two kinds of USB driver:

- **VCP (virtual COM port)** — the adapter appears as a serial device
  (`/dev/cu.*`, `/dev/ttyUSB*`, `COMx`). Used by the generic USB-UART adapters
  and by the **USB-ISS** (its I2C and serial modes both use a CDC serial port).
  Install the vendor's VCP driver if the OS does not include one.
- **libusb (MPSSE)** — the **FT232H** in I2C/JTAG mode is opened by pyftdi
  through libusb, not as a COM port.

| OS | VCP (UART, USB-ISS) | libusb (FT232H MPSSE) |
|----|---------------------|------------------------|
| **macOS** | out of the box | install libusb with Homebrew (`brew install libusb`) if it is not already present |
| **Linux** | out of the box (add your user to `dialout`) | add a `udev` rule granting access to the FTDI VID (`0403`), see below |
| **Windows** | vendor VCP driver | replace the driver with **WinUSB/libusbK** with [Zadig](https://zadig.akeo.ie/) |

> On Windows the FT232H can be a COM port **or** a libusb MPSSE device, not both.
> Switch it to WinUSB with Zadig for I2C/JTAG; revert to the VCP driver to use it as a UART.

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

The default adapter. It drives the **UART DTM (`DTM_TYPE=1`)**.

**Wiring**: three wires to the DTM UART pins of the board.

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
specific device when several are attached. With `-p`, the adapter type is deduced
from that port (USB-ISS serial mode for a USB-ISS port, `generic` for any other), so
other connected adapters cause no ambiguity.

**FTDI fast mode.** For **FTDI** chips only, the tools use `pyftdi` (libusb) to
lower the chip's latency timer to about 1 ms, from the VCP driver's default of about
16 ms. It is used automatically when `pyftdi` is installed
(the `[ftdi]` extra) and the port is an FTDI; `--slow` (on every command-line
tool, or the gdbserver GUI's **Fast** checkbox) forces the standard driver.
On dual/quad-channel parts (FT2232H/FT4232H) fast mode opens the channel that
matches the selected port; if the channel cannot be identified the standard
driver is used.

**Bring-up / diagnostics.** If the link does not come up, `diagnostics/uart_diag.py`
detects the adapter and checks each layer (adapter → auto-baud → DM/SBA), with PASS
or FAIL and a hint for each; it also reports whether FTDI fast mode is available. For
a link that returns nothing, `--loopback`, `--sniff` and `--scan` test the adapter,
the wiring and the DTM separately, byte by byte.

**Limitation.** The FT232R is a USB Full-Speed device. On macOS it has a fixed
latency of about 6 ms per round trip, which fast mode cannot remove: fine for
loading, but a USB-ISS or an FT232H steps faster.

---

## USB-ISS (Devantech / Robot Electronics)

<img src="images/usb-iss.png" alt="The Devantech USB-ISS adapter" width="320">

A CDC-ACM USB adapter with a byte-command protocol. **One adapter drives two
transports:** I2C (`DTM_TYPE=2`) and, in its serial mode, UART (`DTM_TYPE=1`).
Its low USB round-trip latency makes interactive debugging responsive.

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
arvern-loader --transport i2c --i2c-addr 0x30 --i2c-speed 400k fw.elf
```

- `--i2c-addr` — the DTM's 7-bit I2C target address (`I2C_ADDR` on `arv_dtm`;
  the IP default and the tool default are both `0x30`).
- `--i2c-speed` — SCL clock: `100k` / `400k` / `1000k`. The DTM clock-stretches
  during each read; `1000k` needs the DTM clock at 40 MHz or more
  (`f_clk ≥ 40·f_SCL`), otherwise use `400k`. Within that limit, use the fastest
  rate at which the wiring is reliable.

**Bring-up:** `diagnostics/i2c_diag.py --adapter usb-iss` (checks ISS_VERSION, the
DTM ACK, then `dmstatus` + an SBA read).

### As UART (serial mode)

The USB-ISS can also be a USB↔UART bridge. Its serial mode is a command
protocol, not a transparent COM port. With the default `--adapter auto`, the
command-line tools detect the USB-ISS and use that protocol; `--adapter generic` (or
the **UART** entry of the GUIs) treats it as a transparent COM port, and the
auto-baud handshake fails. Pass `--adapter usb-iss` to force it when another serial adapter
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

In the GUIs, pick **"UART (USB-ISS)"** in the link dropdown.

**Bring-up:** `diagnostics/uart_diag.py --adapter usb-iss`: it checks that the
USB-ISS answers ISS_VERSION, brings the link up (serial-mode set-up, break, `0x80`
auto-baud), then reads `dmstatus` and a memory word over SBA.

**Limitations.**
- **Keep the baud rate at or below about 400 000.** Higher rates reduce the timing
  margin between the DTM's auto-baud and the USB-ISS and become unreliable, with no
  gain for stepping.
- Serial mode is not pipelined (each request is sent, then polled), so loading is
  slightly slower than with an FTDI adapter. Stepping is faster, because of the low
  USB latency.

---

## FT232H (e.g. Adafruit FT232H breakout)

<img src="images/ft232h.jpeg" alt="An Adafruit FT232H breakout board" width="320">

An FTDI USB **High-Speed** multi-protocol chip (MPSSE). **One board drives three
transports:** UART (`DTM_TYPE=1`), I2C (`DTM_TYPE=2`), and JTAG (`DTM_TYPE=0`).
It needs the `[ftdi]` extra (`pyftdi`) and libusb access (see the driver table above).

For I2C and JTAG (MPSSE), the FT232H is addressed by a **pyftdi URL**, not a serial
port: the default `ftdi://ftdi:232h/1` selects the first FT232H; pass `-p ftdi://…`
to select another.

### As UART

As a UART it is an FTDI serial adapter like any other: `--transport uart` drives
it, with fast mode. Use the VCP driver (on Windows, revert the Zadig change).

### As I2C (MPSSE)

**Wiring** — the FT232H has no on-board pull-ups; add them.

```
  FT232H D0 (ADBUS0) ───  DTM SCL          (+ pull-up to 3V3)
  FT232H D7 (ADBUS7) ───  D0 / DTM SCL     (SCL feedback for clock stretching)
  FT232H D1 + D2 tied ──  DTM SDA          (+ pull-up to 3V3)   (D1 drives, D2 senses)
  FT232H GND         ───  DTM GND
```

**The D7–D0 jumper is required.** The tools enable clock stretching, and pyftdi
implements it by sensing SCL on D7 (ADBUS7). Without the jumper the FT232H
never sees the DTM hold SCL low, so responses are corrupted or the
link does not come up.

**Select it**

```bash
arvern-loader --transport i2c --adapter ft232h --i2c-speed 400k fw.elf
arvern-gdbserver --cli --transport i2c --adapter ft232h
```

In the GUIs, pick **"I2C (FT232H)"** in the link dropdown.

**Bring-up:** `diagnostics/i2c_diag.py --adapter ft232h` (opens the FT232H through
pyftdi, then checks the DTM ACK, `dmstatus` and an SBA read).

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
(`--jtag-freq`). The transport implements the DMI scan protocol,
including the busy / `dmireset` recovery.

**Bring-up:** `diagnostics/jtag_diag.py`: it reads the IDCODE (`0x080001F7` on the
DE0-Nano-SoC reference board, `0x080011F7` on the Tang Console 138K, `0x000001F7` at
the IP default) and `dtmcs`, forces a busy → `dmireset` recovery cycle, then brings
the DM up and reads `dmstatus` and a memory word over SBA, which can be compared with
the same reads over I2C or UART.

**Limitation.** libusb access is the usual first obstacle: see the driver table
above (udev on Linux, Zadig on Windows).

---

## J-Link / OpenOCD (JTAG)

<img src="images/jlink.jpg" alt="A SEGGER J-Link debug probe" width="240">

The aRVern JTAG DTM is the **standard RISC-V one**, so OpenOCD (with any adapter it
supports) and the SEGGER J-Link GDB Server work with a `DTM_TYPE=0` build **without
`arvern-tools`**. Both FPGA reference boards build the JTAG DTM by default
(`DTM_TYPE=0`).

**Wiring** (J-Link 20-pin → aRVern TAP). Connect `VTref` to the
target's I/O voltage: without it the J-Link does not detect the target:

```
  J-Link VTref (pin 1)  ───  target 3V3     (voltage sense — required)
  J-Link TCK   (pin 9)  ──►  TCK
  J-Link TDI   (pin 5)  ──►  TDI
  J-Link TDO   (pin 13) ◄──  TDO
  J-Link TMS   (pin 7)  ──►  TMS
  J-Link nTRST (pin 3)  ──►  TRST            (optional)
  J-Link GND   (pin 4)  ───  GND
```

The FPGA reference boards wire no TRST.

**Config** — save as `arvern-jlink.cfg` (the core has no program buffer, so memory
access uses System Bus Access):

```tcl
adapter driver jlink            ;# older OpenOCD: "interface jlink"
transport select jtag
adapter speed 1000              ;# kHz — start slow, raise once stable
reset_config none               ;# no SRST/TRST wired -> reset via the DM's ndmreset

set _CHIPNAME arvern
# aRVern's JTAG DTM: 5-bit IR. The IDCODE is a build parameter and a mismatch only
# warns: 0x080001F7 is the DE0-Nano-SoC reference board, 0x080011F7 the Tang Console
# 138K, 0x000001F7 the IP default.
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
[JTAG DTM documentation](https://arvern-silicon.com/docs/ips/arv_dtm_jtag/#openocd);
the IDCODE layout is described in
[`arv_dtm.md`](https://arvern-silicon.com/docs/ips/arv_dtm/). OpenOCD prints the IDCODE it reads at
start-up (with an FT232H, `diagnostics/jtag_diag.py` reads it too): set `-expected-id`
to that value.

**Then debug with GDB:**

```bash
openocd -f arvern-jlink.cfg                 # terminal 1: debug server (gdb port :3333)

riscv-none-elf-gdb fw.elf                   # terminal 2
(gdb) target extended-remote :3333
(gdb) load
(gdb) break main
(gdb) continue
```

Here OpenOCD is the GDB server: `arvern-gdbserver` and the `arvern-tools` JTAG
transport are not used. The same `.cfg` works with any JTAG probe OpenOCD supports:
replace the `adapter driver` line with that probe's set-up. An FT232H, for instance,
needs `adapter driver ftdi` plus its `ftdi vid_pid` and `ftdi layout_init` lines (the
boards' `arvern-ft232h-gdb.cfg` has them).

---

## J-Link (cJTAG)

A `DTM_TYPE=3` build exposes the two-pin **cJTAG** (IEEE 1149.7 OScan1) DTM.
arvern-tools does not drive it; use a **J-Link in its cJTAG
mode**:

- **SEGGER Ozone** — select **cJTAG** as the target interface when connecting.
- **J-Link GDB Server** — then debug with GDB or an IDE as with any GDB server.

OpenOCD over cJTAG is not validated. Wiring (VTref, TMSC to the TMS pin, TCKC to the
TCK pin, GND), the bus keeper TMSC needs, the TCKC frequency range and the expected
IDCODE are in the
[cJTAG DTM documentation](https://arvern-silicon.com/docs/ips/arv_dtm_cjtag/#bring-up-with-a-j-link).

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
| J-Link, or any OpenOCD probe | 0 | JTAG | OpenOCD / J-Link GDB Server | *(not arvern-tools)* | — |
| J-Link | 3 | cJTAG | J-Link cJTAG mode (Ozone / J-Link GDB Server) | *(not arvern-tools)* | — |
