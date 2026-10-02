# Changelog

All notable changes to `arvern-tools` are listed here. Versions follow
[Semantic Versioning](https://semver.org/) and are released together with the aRVern core.

## Versions

| Version | Date |
|---|---|
| [1.0.0](#v1.0.0) | Oct 2, 2026 |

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
