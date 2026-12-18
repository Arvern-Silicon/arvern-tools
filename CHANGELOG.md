# Changelog

All notable changes to `arvern-tools` are listed here. Versions follow
[Semantic Versioning](https://semver.org/) and are released together with the aRVern core.

## Versions

| Version | Date |
|---|---|
| [1.1.0](#v1.1.0) | Dec 18, 2026 |
| [1.0.0](#v1.0.0) | Oct 2, 2026 |

<a id="v1.1.0"></a>

## 1.1.0

Follows aRVern core 1.1.0. Works with 1.0.x cores unchanged.

### Added

- **Software breakpoints are handled by `arvern-gdbserver`** (`Z0`) instead of GDB
  patching memory: they are removed when a session ends or crashes, and a breakpoint in
  read-only memory is reported instead of never firing
  ([breakpoints](doc/tools/gdbserver.md#breakpoints--watchpoints)).
- **`arvern-gdbserver --memory-map`** describes the ROM regions to GDB (for example
  `rom:0x20000000+32K`, or `@FILE`), so that GDB uses hardware breakpoints there by
  itself.
- **`arvern-minidebug --break-baud`**, the UART break baud the other tools already had;
  the `arvern-gdbserver` panel honours it too.
- `arvern-minidebug` shows the core's cache sideband (`marv_cfg[28]`, `CACHE_IF_EN`) in
  **Core info…** and in the CSR tab.
- **[Caches and the debugger](doc/troubleshooting.md#caches-and-the-debugger)**: how
  debugger memory accesses stay coherent with `arv_icache` / `arv_dcache`, and the SoC
  wiring this relies on.

### Changed

- **`arvern-loader` starts an ELF at its entry point** (`e_entry`) instead of the reset
  vector; with `--no-run` the PC is left there. Raw binaries are unchanged.
- **`detach` in GDB lets the program run**: the server removes its breakpoints and
  watchpoints and resumes the hart, instead of leaving it halted.
- **The RTT port listens on localhost only**, whatever `--listen` says; use
  `--rtt-port HOST:PORT` to expose it. Opening either port to the network logs a
  warning: the server has no authentication.
- **An explicit `-p` selects the adapter** from that port's USB ID (or an `ftdi://` URL),
  so other plugged-in adapters no longer make it ambiguous; `--adapter usb-iss` only
  considers USB-ISS ports.
- **Core 1.1.0's `dcsr` reset value** (`stopcount` and `stoptime` set) is supported:
  `arvern-gdbserver` behaves the same on 1.0.x and 1.1.0 cores, and leaves `stoptime` as
  the core reset it.
- Images whose size is not a multiple of 4 load faster, and the diagnostics' memory check
  no longer halts a running core.
- **The mock target** (`arvern_debug.mock`) models the Debug Module more closely and can
  simulate a slow core, a busy or failing system bus, RV32E and a core without `tinfo`
  ([library](doc/tools/library.md)).
- **Documentation**: the FT232H I2C wiring now shows the D7–D0 jumper that clock
  stretching needs ([adapters](doc/adapters.md)); `target extended-remote`, the
  Tang Console 138K values and the mock's options are documented.

### Fixed

- **Debug link.** A busy JTAG response during a fast memory transfer could write past the
  end of the block or return the wrong words. After a timeout or a failed access, the
  next command could get stale data on JTAG, UART and USB-ISS: the link now
  resynchronises. FT2232H/FT4232H fast mode opens the selected channel, not always the
  first. A failed connection releases the port, so a retry no longer ends in "device
  busy".
- **Debug Module.** Memory access now waits for a slow or busy system bus: writes could be
  dropped and reads return stale data. A reset after a reset-halt runs instead of halting
  again, single-step waits for the instruction to execute, resuming a running core no
  longer times out, and RV32E cores are detected when `misa` reads 0.
- **`arvern-gdbserver`.** A malformed packet or a source-level `next` reaching a `wfi` no
  longer stops the server, and packets with a bad checksum are rejected instead of
  executed. Breakpoints and watchpoints left by a crashed session are cleared. A read and
  a write watchpoint on one address no longer share a trigger. Stop ends an active
  session. RV32E cores expose `x0`–`x15` only.
- **`arvern-minidebug` and the gdbserver panel.** Unplugging the adapter shows "link
  lost" and Disconnect always works. Reset and Load clear the breakpoints cleanly: none stays
  in memory, and new ones work. Editing an array or struct in
  the watch table no longer zeroes the bytes beyond the 8 shown; values at `0x80000000`
  and above are no longer shown as negative; closing a window during an operation no
  longer crashes.
- **Command line.** Invalid values are rejected instead of wrapped or masked
  (`arvern-cli reg 33` wrote `x1`, `csr 0x1300` wrote `mstatus`; `-b 0`; an 8-bit
  `--i2c-addr`), `reg` accepts hex, and a missing image file or an unplugged adapter gives
  an error message instead of a traceback.

### Upgrading from 1.0.0

1. `arvern-loader` starts an ELF at its entry point, no longer at the reset vector. If the
   image relies on boot code at the reset vector, load it with `arvern-cli load --run`,
   which still starts there.
2. `detach` in GDB now resumes the hart.
3. `arvern-gdbserver --listen HOST:PORT` no longer exposes the RTT port: add the host to
   `--rtt-port HOST:PORT`.
4. Out-of-range values (`arvern-cli reg 33`, an I2C address above `0x7f`, `-b 0`) are now
   errors; in the library, `I2cTransport` raises `ValueError` for such an address instead
   of masking it.
5. FT232H used for I2C: add the jumper from D7 (ADBUS7) to D0 (SCL) shown in the wiring
   diagram; clock stretching does not work without it.

<a id="v1.0.0"></a>

## 1.0.0

First public release: host-side tools for the external debug interface of the aRVern core
(RISC-V Debug 1.0, frozen hart), driving the core's `arv_dtm` debug transport from a PC over a
USB adapter. Released with aRVern core 1.0.0. Requires Python 3.10 or later.

### Tools

- **`arvern-loader`**: writes an ELF or binary image, verifies it, and resets the hart into it.
- **`arvern-cli`**: scriptable run control (halt, resume, step, reset) and register, CSR and
  memory access.
- **`arvern-gdbserver`**: a GDB Remote Serial Protocol server for GDB, CLion or VS Code, with
  SEGGER RTT forwarding (`--rtt-port`). Started without arguments it opens a small control
  GUI, or runs headless when the `gui` extra is not installed; `--cli` forces headless.
- **`arvern-minidebug`**: a PySide6 GUI with run control, register, memory and disassembly
  views, and firmware loading.
- **`arvern_debug`**: the layered Python library the tools are built on.

### Transports and adapters

| Transport (`DTM_TYPE`) | arvern-tools adapters | Other host tools |
|---|---|---|
| JTAG (0) | FT232H | OpenOCD (any adapter), J-Link |
| UART (1) | Any USB-UART (FT232R, CP210x, …), Devantech USB-ISS, FT232H | — |
| I2C (2) | Devantech USB-ISS, FT232H | — |
| cJTAG (3) | — (planned) | J-Link in its cJTAG mode (SEGGER Ozone, J-Link GDB Server); OpenOCD over cJTAG is not validated |

- The adapter is detected from its USB id and the serial port is found automatically, in every
  command-line tool. The UART link measures the host baud rate from a single sync character.
- The command-line tools share the link flags (`--transport`, `--adapter`, `-p`, `-b`,
  `--i2c-addr`, `--i2c-speed`, `--jtag-freq`, `--break-baud`, `--slow`); the GUIs offer every
  transport/adapter pair, I2C over an FT232H included, in their link dropdown.

### Verification and diagnostics

- `arvern_debug.mock`: a pure-Python DTM model that answers the exact wire protocol. The test
  suite runs it in-process and over a real pseudo-terminal through the UART transport, so no
  hardware is needed.
- Link diagnostics for each interface (`diagnostics/{uart,i2c,jtag}_diag.py`) and a GDB session
  replay (`diagnostics/rsp_diag.py`).
