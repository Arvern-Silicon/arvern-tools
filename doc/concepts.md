<p align="center">
  <img src="images/aRVern_light.png" alt="aRVern" width="180">
</p>

# Concepts — how the aRVern debug link works

Read this once before reaching for a tool. It's short, and it prevents the two
mistakes that cost everyone their first hour: **using an adapter that doesn't
match the synthesized transport**, and **expecting a program buffer** that isn't
there.

## The one-paragraph model

Your firmware runs on the aRVern core. A small hardware block on the chip — the
**Debug Module (DM)** — can halt the hart, read/write its registers and memory,
and resume it. You reach the DM from your PC through the **Debug Transport Module
(DTM)**, which bridges a physical wire (JTAG, cJTAG, UART or I2C) to the DM's
register bus (**DMI** — the Debug Module Interface). `arvern-tools` is the PC-side
software that speaks to the DTM over JTAG, UART and I2C.

![The debug link: the PC-side arvern-tools reach over USB to a USB adapter (FTDI/CP210x, USB-ISS, or FT232H), which bridges over the physical wire to the on-chip arv_dtm_<phy>; the DTM carries DMI to the Debug Module, which controls the aRVern core running your firmware.](images/debug-link-model.png)

## The single most important rule

> **The chip is built for exactly one transport at a time, and your host adapter
> must match it.**

The transport is a synthesis-time parameter, `DTM_TYPE`:

| `DTM_TYPE` | Transport | Host tools | arvern-tools flag |
|-----------|-----------|------------|-------------------|
| `0` | JTAG | OpenOCD (any adapter), J-Link, or arvern-tools (FT232H) | `--transport jtag` |
| `1` | UART | arvern-tools | `--transport uart` (default) |
| `2` | I2C  | arvern-tools | `--transport i2c` |
| `3` | cJTAG (IEEE 1149.7 OScan1) | a J-Link in its cJTAG mode: SEGGER Ozone (select cJTAG as the target interface when connecting) or J-Link GDB Server. OpenOCD over cJTAG is not validated; cJTAG support in arvern-tools is planned | — |

If you point a UART tool at an I2C-DTM build, the link simply won't come up — the
tool will report an auto-baud / no-response failure. The same happens if a USB-ISS
is driven as a plain COM port (`--adapter generic`, or the GUIs' plain **UART**
item) instead of in its serial mode; the command-line tools' default
`--adapter auto` detects a USB-ISS and drives it correctly. Check `DTM_TYPE` first,
pick the matching adapter and flag in **[adapters.md](adapters.md)**.

## The DMI transaction — the same over every transport

Whatever the wire, one debug operation is one **DMI transaction**: read or write a
7-bit DM register address with 32 bits of data. The transports differ only in how
those bits get framed on the wire:

- **JTAG** — the standard RISC-V JTAG DTM: shift a 41-bit `{address, data, op}`
  scan, with a busy/retry handshake (`dtmcs`).
- **cJTAG** — the same JTAG DTM scans, carried over the two-pin IEEE 1149.7 OScan1
  protocol (TCKC/TMSC).
- **UART / I2C** — aRVern's serial DTMs wrap the same transaction in a compact
  byte frame: a 7-byte request `[0x55][addr][data₃₁‥₀][op]` and a 5-byte response
  `[status][data₃₁‥₀]`.

Because the transaction is identical, everything *above* the transport — the
Debug Module logic, the loader, the GDB server — is transport-agnostic. That's why
the same `dmstatus` value comes back whether you're on UART, I2C, JTAG or cJTAG (a handy
cross-check during bring-up).

## Frozen-hart: no program buffer

aRVern uses the **frozen-hart / abstract-access** model of the debug spec, with
**no program buffer**. In practice:

- **Registers** (GPRs `x0`–`x31`, CSRs) are read/written by *abstract commands*.
- **Memory** is accessed by **System Bus Access (SBA)** — the DM reads/writes the
  system bus directly, independent of the hart.
- There is **no** injected-instruction program buffer.

This matters mainly for **OpenOCD/JTAG**: configure it for sysbus memory access
(`riscv set_mem_access sysbus`). The native tools already do the right thing.

## Auto-baud (UART) and clock-stretch (I2C)

- **UART**: the DTM has no fixed baud. It *measures* the host's baud from a single
  leading `0x80` sync character (its low period is exactly 8 bit-times) and echoes
  `0x80` back. So the host picks the rate; the DTM tracks it, anywhere from
  `16·f_clk/AB_BREAK_CLKS` up to `f_clk/16` (`f_clk` = the DTM clock; see the
  [UART DTM documentation](https://github.com/Arvern-Silicon/arvern-ips/blob/main/arv_dtm/doc/arv_dtm_uart.md)).
  If the requested rate does not lock, the host retries a few standard rates and
  continues at the first one that does; `-v` reports which.
- A **line break** re-arms the UART DTM from any stuck state — the reliable
  recovery. The host makes it by sending a `0x00` at `--break-baud` (default 300,
  a 30 ms low); it must last longer than `AB_BREAK_CLKS/f_clk`, which the default
  covers for `f_clk` of about 35 MHz and above with the IP's default
  `AB_BREAK_CLKS`. For a slower DTM clock, lower `--break-baud` (150 gives 60 ms).
- **I2C**: the DTM is an I2C **target**. One DMI transaction is a single combined
  write-then-read with a repeated START; the DTM **clock-stretches** (holds SCL
  low) while the DMI op completes, so the master simply waits — no polling. The
  DTM clock must run at 40× SCL or more (40 MHz for `--i2c-speed 1000k`).

## Interactive debugging is latency-bound, not bandwidth-bound

The thing that surprises people: **for stepping and inspecting, the USB
round-trip latency of your adapter matters far more than its baud/clock rate.** A
single-step is a handful of DMI transactions that *can't* be pipelined (resume →
halt → read depends on the halt it triggers), so each pays one USB round-trip.
Raising the baud only shaves microseconds of wire time off a millisecond-scale USB
round-trip. This is why a low-latency CDC adapter at a modest rate can out-step a
faster FTDI link — see the per-adapter notes in **[adapters.md](adapters.md)**.

## Conventions shared by the tools

The front-ends (`arvern-loader` / `-cli` / `-gdbserver` / `-minidebug`) share the
link flags, so what you learn on one carries over (in the GUIs they pre-select the
link rather than open it):

- **`--transport {uart,i2c,jtag}`** selects the physical link — and it **must match**
  the chip's synthesized `DTM_TYPE` (see the rule above).
- **`--adapter {auto,generic,usb-iss,ft232h}`** picks the host USB bridge; the
  default `auto` detects it by USB id (see [adapters.md](adapters.md)).
- **The port auto-detects** when you omit `-p/--port` (or pass `-p auto`): the sole
  USB serial device is used, or the candidates are listed if there's more than one.
  JTAG and I2C over an FT232H need no serial port (`-p ftdi://…` picks an FT232H).
- Other shared flags: **`-b/--baud`**, **`--jtag-freq`** (TCK in Hz, default
  1 MHz), and for I2C **`--i2c-addr`** / **`--i2c-speed`**.
- The command-line tools (not minidebug) also take **`-t/--timeout`**,
  **`--break-baud`** (UART break length, above) and **`--slow`** (no FTDI fast
  mode). **`-v`/`-vv`** raise the log level in every tool.

## The software layers (for the curious)

The library mirrors the RTL's own decomposition, so adding a transport is one new
class:

| Layer | Module | Responsibility |
|-------|--------|----------------|
| Transport | `arvern_debug.transport` | raw frames over a link (UART auto-baud, I2C, JTAG scans, USB-ISS/FT232H adapters) |
| DMI codec | `arvern_debug.dmi` | the `[0x55][addr][data][op]` request / `[status][data]` response framing |
| Debug Module | `arvern_debug.dm` | halt/resume/step, reset(-halt), SBA memory, abstract GPR/CSR, triggers |
| Target | `arvern_debug.target` | byte-oriented memory, register dumps, ELF/binary load + verify, `open_uart`/`open_i2c`/`open_jtag` |
| Protocols on top | `arvern_debug.{rtt,symbols,source,disasm}` | SEGGER RTT, ELF symbols/DWARF, disassembly — target-agnostic, no Qt |
| Front-ends | `arvern_debug.{cli,loader,gdbserver,gui}` | the user-facing tools |
| Test double | `arvern_debug.mock` | a pure-Python fake DTM — the whole stack, no hardware |

Next: **[adapters.md](adapters.md)** to wire up and select your specific adapter.
