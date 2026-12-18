<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)"
            srcset="doc/images/aRVern_dark_title.png">
    <img src="doc/images/aRVern_light_title.png" alt="aRVern" width="500">
  </picture>
</p>

# arvern-tools

Host-side tools for the [aRVern](https://github.com/Arvern-Silicon) RISC-V core's
**external debug interface**: a Python stack for Windows, Linux and macOS
for loading firmware and debugging the core from a PC.

aRVern implements the ratified **RISC-V Debug Specification 1.0** without a program
buffer: registers are accessed with abstract commands, memory through System Bus
Access. Its Debug Transport Module (`arv_dtm`) carries the same DMI transaction over
four physical links: **JTAG, cJTAG, UART and I2C**. These tools drive the JTAG, UART
and I2C links from a PC through a USB adapter; a cJTAG target is debugged with a
third-party probe that supports IEEE 1149.7 (for example a J-Link).

<p align="center">
  <img src="doc/images/debug-link-model.png"
       alt="The debug link: arvern-tools on the host PC reach over USB to a USB adapter (FTDI/CP210x, USB-ISS, or FT232H), which bridges over JTAG/UART/I2C to the on-chip arv_dtm; the DTM carries DMI to the Debug Module, which controls the aRVern core running your firmware."
       width="720">
</p>

Start with **[doc/concepts.md](https://arvern-silicon.com/docs/tools/concepts/)** (how the link works),
then choose an adapter in **[doc/adapters.md](https://arvern-silicon.com/docs/tools/adapters/)**.

## The tools

| Tool | What it does |
|------|--------------|
| **[`arvern-loader`](https://arvern-silicon.com/docs/tools/loader/)** | writes an ELF or binary image, verifies it and resets the hart into it, in one command |
| **[`arvern-cli`](https://arvern-silicon.com/docs/tools/cli/)** | scriptable run control (halt/resume/step/reset), register/CSR/memory access |
| **[`arvern-gdbserver`](https://arvern-silicon.com/docs/tools/gdbserver/)** | a GDB Remote Serial Protocol server: debug from GDB, CLion or VS Code |
| **[`arvern-minidebug`](https://arvern-silicon.com/docs/tools/minidebug/)** | a PySide6 GUI: run control, register/memory/disassembly views, firmware loading |
| **[`arvern_debug`](https://arvern-silicon.com/docs/tools/library/)** (library) | the layered Python API the tools are built on — usable from your own scripts |

## Transports & adapters at a glance

A chip or FPGA build contains **one** transport (`DTM_TYPE`), and the host adapter
must match it. The supported adapters:

| Adapter | Transport | Command-line flags |
|---------|-----------|--------------------|
| Generic USB-UART (FT232R, CP210x, …) | UART | `--transport uart` (default) |
| **USB-ISS** (Devantech) | UART | `--transport uart --adapter usb-iss` |
| **USB-ISS** (Devantech) | I2C  | `--transport i2c --adapter usb-iss` |
| **FT232H** (e.g. Adafruit) | UART | `--transport uart` |
| **FT232H** (e.g. Adafruit) | I2C  | `--transport i2c --adapter ft232h` |
| **FT232H** (e.g. Adafruit) | JTAG | `--transport jtag` |
| **J-Link**, or any probe **OpenOCD** supports | JTAG | not `arvern-tools`: OpenOCD or the SEGGER tools (the JTAG DTM is the standard RISC-V one) |
| **J-Link** | cJTAG (IEEE 1149.7 OScan1) | not `arvern-tools`: SEGGER Ozone or the J-Link GDB Server, with cJTAG selected as the target interface |

The command-line tools (`arvern-loader`, `arvern-cli`, `arvern-gdbserver`) select the
link with these flags. The GUIs (`arvern-minidebug` and the `arvern-gdbserver` panel)
select it from a drop-down list with one entry per transport/adapter pair; there, the
flags only pre-select the entry.

`--adapter` defaults to **`auto`**, which detects the connected adapter by its USB
ID, so `--transport` is usually enough. Pass `--adapter` explicitly, as in the table,
to force a choice when several adapters are plugged in. Wiring, driver set-up and
trade-offs: **[doc/adapters.md](https://arvern-silicon.com/docs/tools/adapters/)**.

## Release notes

Latest release: **1.1.0**. What changed in each release: [`CHANGELOG.md`](CHANGELOG.md).

## Install

```bash
git clone https://github.com/Arvern-Silicon/arvern-tools.git
cd arvern-tools
python -m venv .venv && source .venv/bin/activate

pip install '.[elf]'          # CLI + loader + gdbserver with ELF support (the common case)
pip install '.[elf,ftdi]'     # ... plus FT232H (MPSSE I2C/JTAG) and low-latency FTDI UART
pip install '.[gui,ftdi]'     # ... plus the GUIs (PySide6, ELF, disassembly)
pip install -e '.[dev]'       # editable install + test suite
```

Each command installs the base package plus the extras it names; list every extra
you want in one command. Requires **Python ≥ 3.10** and `pyserial`. Optional extras:
`elf` (ELF loading), `gui` (includes `elf` and `disasm`), `ftdi` (pyftdi/libusb for
FT232H + FTDI fast mode), `disasm`, `dev`.

## Quickstart (UART)

Build the core with its debug interface enabled and `DTM_TYPE=1`. Check that the
adapter's I/O voltage matches the target's (typically 3.3 V), then wire
**host TX → DTM RX**, **host RX ← DTM TX** and **GND**:

```bash
arvern-cli info                          # is the link up? what's the hart doing?
arvern-loader fw.elf                     # write + verify + reset & run
arvern-gdbserver --cli                   # GDB server on localhost:3333
```

`arvern-gdbserver` with no arguments opens its control GUI when the `[gui]` extra is
installed, and otherwise starts the headless server.

Every tool detects the serial port when `-p` is omitted: it uses the only USB serial
device, or lists the candidates when there are several. The host chooses the baud
rate, which the UART DTM measures (range and details in [doc/concepts.md](https://arvern-silicon.com/docs/tools/concepts/#auto-baud-uart-and-clock-stretch-i2c)).

## Documentation

Start with these two, in order:

1. **[doc/concepts.md](https://arvern-silicon.com/docs/tools/concepts/)** — how the link works: DMI over JTAG, cJTAG, UART and I2C,
   the `DTM_TYPE` matching rule, debugging without a program buffer, why interactive
   debug depends on latency.
2. **[doc/adapters.md](https://arvern-silicon.com/docs/tools/adapters/)** — every supported USB adapter: wiring,
   drivers, how to select it, and bring-up.

Reference (the per-tool pages are linked from the [tools table](#the-tools)):

| Reference | For |
|-----------|-----|
| **[doc/troubleshooting.md](https://arvern-silicon.com/docs/tools/troubleshooting/)** | symptom → cause → fix when a link does not come up |
| `diagnostics/{uart,i2c,jtag}_diag.py` | per-interface link diagnostics (bring-up / fault isolation) |
| `diagnostics/rsp_diag.py` | GDB/IDE session diagnostics — replays a handshake against a running `arvern-gdbserver` |

## Library usage

```python
from arvern_debug import Target

t = Target.open_uart("/dev/cu.usbserial-XXXX", baud=115200)   # or open_i2c / open_jtag
t.halt()
print(hex(t.read_word(0x20000000)))
t.write_reg(5, 0xcafef00d)
t.load_elf("fw.elf", verify=True)
t.reset()          # run the new image from the reset vector
```

## Testing (no hardware)

`arvern_debug.mock` is a pure-Python model of the DTM that answers the wire protocol.
The test suite runs it in-process and over a PTY, through the real `UartTransport` and
pyserial. It needs the `dev` extra (`pip install -e '.[dev]'`):

```bash
pytest
```

## Licence

BSD-3-Clause. See [LICENSE](LICENSE).
