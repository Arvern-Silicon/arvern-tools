<p align="center">
  <img src="images/aRVern_light.png" alt="aRVern" width="180">
</p>

# Concepts — how the aRVern debug link works

Read this page before using a tool. It prevents the two usual first mistakes:
**an adapter that does not match the synthesised transport**, and **expecting a
program buffer**, which the core does not have.

## Model

Your firmware runs on the aRVern core. A small hardware block on the chip — the
**Debug Module (DM)** — can halt the hart, read/write its registers and memory,
and resume it. You reach the DM from your PC through the **Debug Transport Module
(DTM)**, which bridges a physical link (JTAG, cJTAG, UART or I2C) to the DM's
register bus, the **Debug Module Interface (DMI)**. `arvern-tools` is the PC-side
software that speaks to the DTM over JTAG, UART and I2C.

![The debug link: the PC-side arvern-tools reach over USB to a USB adapter (FTDI/CP210x, USB-ISS, or FT232H), which bridges over the physical wire to the on-chip arv_dtm_<phy>; the DTM carries DMI to the Debug Module, which controls the aRVern core running your firmware.](images/debug-link-model.png)

## Main rule

> **The chip is built for exactly one transport at a time, and your host adapter
> must match it.**

The transport is a synthesis-time parameter, `DTM_TYPE`:

| `DTM_TYPE` | Transport | Host tools | arvern-tools flag |
|-----------|-----------|------------|-------------------|
| `0` | JTAG | OpenOCD (any adapter), J-Link, or arvern-tools (FT232H) | `--transport jtag` |
| `1` | UART | arvern-tools | `--transport uart` (default) |
| `2` | I2C  | arvern-tools | `--transport i2c` |
| `3` | cJTAG (IEEE 1149.7 OScan1) | a J-Link in its cJTAG mode: SEGGER Ozone (select cJTAG as the target interface when connecting) or J-Link GDB Server. OpenOCD over cJTAG is not validated; arvern-tools does not drive cJTAG | — |

If the transport does not match (for example `--transport uart` against an I2C
build), the link does not come up and the tool reports an auto-baud or no-response
failure. The same happens when a USB-ISS is opened as a plain COM port
(`--adapter generic`, or the **UART** entry of the GUIs) instead of in its serial
mode. The command-line default, `--adapter auto`, detects a USB-ISS and uses the
right mode. Check `DTM_TYPE` first,
then pick the matching adapter and flag in **[adapters.md](adapters.md)**.

## The DMI transaction — the same over every transport

On every transport, one debug operation is one **DMI transaction**: a read or a
write of a DM register, with a 7-bit address and 32 bits of data. The transports
differ only in how they frame those bits:

- **JTAG** — the standard RISC-V JTAG DTM: shift a 41-bit `{address, data, op}`
  scan, with a busy/retry handshake (`dtmcs`).
- **cJTAG** — the same JTAG DTM scans, carried over the two-pin IEEE 1149.7 OScan1
  protocol (TCKC/TMSC).
- **UART / I2C** — aRVern's serial DTMs wrap the same transaction in a
  byte frame: a 7-byte request `[0x55][addr][data₃₁‥₀][op]` and a 5-byte response
  `[status][data₃₁‥₀]`.

Because the transaction is the same, everything above the transport (the Debug
Module code, the loader, the GDB server) is independent of it. `dmstatus` reads the
same value over every transport, which is a useful check during bring-up.

## Frozen-hart: no program buffer

aRVern implements the debug specification with **no program buffer** (the
*frozen-hart* model: the halted hart executes nothing). In practice:

- **Registers** (GPRs `x0`–`x31`, or `x0`–`x15` on an RV32E core, and CSRs) are read/written by *abstract commands*.
- **Memory** is accessed by **System Bus Access (SBA)** — the DM reads/writes the
  system bus directly, independent of the hart. SBA arbitrates for the
  core's data bus, so it works with the hart **halted or running**; registers
  need a halted hart.

This matters for **OpenOCD**: configure it for system-bus memory access
(`riscv set_mem_access sysbus`). The `arvern-tools` programs need no setting.

## Auto-baud (UART) and clock-stretch (I2C)

- **UART**: the DTM has no fixed baud rate. It measures the host's rate from a leading
  `0x80` sync character, whose low period is 8 bit times, and echoes `0x80` back.
  The host therefore chooses the rate, anywhere from
  `16·f_clk/AB_BREAK_CLKS` up to `f_clk/16` (`f_clk` = the DTM clock; see the
  [UART DTM documentation](https://arvern-silicon.com/docs/ips/arv_dtm_uart/)).
  If the requested rate does not lock, the host retries a few standard rates and
  continues at the first one that does; `-v` reports which.
- A **line break** returns the UART DTM to auto-baud from any state. The host
  produces it by sending `0x00` at `--break-baud` (default 300: 30 ms low). The
  break must last longer than `AB_BREAK_CLKS/f_clk`: with the IP's default
  `AB_BREAK_CLKS`, the default break covers an `f_clk` of about 35 MHz and above.
  For a slower DTM clock, lower `--break-baud` (150 gives 60 ms). The Tang Console
  138K (33.854 MHz) is below that: use `--break-baud 150` there.
- **I2C**: the DTM is an I2C **target**. One DMI transaction is a single combined
  write-then-read with a repeated START; the DTM **stretches the clock** (holds SCL
  low) until the DMI operation completes, so the host waits without polling. The
  DTM clock must run at 40× SCL or more (40 MHz for `--i2c-speed 1000k`).

## Interactive debugging is latency-bound, not bandwidth-bound

**For stepping and inspecting, the USB round-trip latency of the adapter matters
far more than its baud or clock rate.** A single step is a few DMI transactions that
cannot be pipelined (resume, wait for the halt, then read), so each costs one USB
round trip. Raising the baud rate removes microseconds of wire time from a round trip
of milliseconds. A low-latency CDC adapter at a modest rate can therefore step faster
than a faster FTDI link: see the per-adapter notes in **[adapters.md](adapters.md)**.

## Conventions shared by the tools

The tools (`arvern-loader`, `arvern-cli`, `arvern-gdbserver`, `arvern-minidebug`)
share the link flags; in the GUIs they pre-select the link instead of opening it:

- **`--transport {uart,i2c,jtag}`** selects the physical link, which must match the
  chip's `DTM_TYPE`.
- **`--adapter {auto,generic,usb-iss,ft232h}`** picks the host USB bridge; the
  default `auto` detects it by USB id (see [adapters.md](adapters.md)).
- **The serial port is detected** when `-p/--port` is omitted (or `-p auto`): the
  only USB serial device is used, or the candidates are listed when there are
  several. JTAG and I2C over an FT232H need no serial port: the first FT232H is
  opened, and `-p ftdi://…` selects another.
- Other shared flags: **`-b/--baud`**, **`--jtag-freq`** (TCK in Hz, default
  1 MHz), and for I2C **`--i2c-addr`** / **`--i2c-speed`**.
- The command-line tools (not minidebug) also take **`-t/--timeout`**,
  **`--break-baud`** (UART break length, above) and **`--slow`** (no FTDI fast
  mode). **`-v`/`-vv`** raise the log level in every tool.

## Software layers

The library has the same layers as the RTL, so a new transport is one new class:

| Layer | Module | Responsibility |
|-------|--------|----------------|
| Transport | `arvern_debug.transport` | raw frames over a link (UART auto-baud, I2C, JTAG scans, USB-ISS/FT232H adapters) |
| DMI codec | `arvern_debug.dmi` | the `[0x55][addr][data][op]` request / `[status][data]` response framing |
| Debug Module | `arvern_debug.dm` | halt/resume/step, reset(-halt), SBA memory, abstract GPR/CSR, triggers |
| Target | `arvern_debug.target` | byte-oriented memory, register dumps, ELF/binary load + verify, `open_uart`/`open_i2c`/`open_jtag` |
| Protocols on top | `arvern_debug.{rtt,symbols,source,disasm}` | SEGGER RTT, ELF symbols/DWARF, disassembly — target-agnostic, no Qt |
| Front-ends | `arvern_debug.{cli,loader,gdbserver,gui}` | the user-facing tools |
| Test double | `arvern_debug.mock` | a pure-Python DTM model: runs the whole stack without hardware |

Next: **[adapters.md](adapters.md)** to wire and select your adapter.
