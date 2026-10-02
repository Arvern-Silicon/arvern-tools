<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)"
            srcset="doc/images/aRVern_dark_title.png">
    <img src="doc/images/aRVern_light_title.png" alt="aRVern" width="500">
  </picture>
</p>

# arvern-tools

Host-side tools for the [aRVern](https://github.com/Arvern-Silicon) RISC-V core's
**external debug interface** — a portable (Windows / Linux / macOS) Python stack
for loading firmware and debugging the core from a PC.

aRVern implements the ratified **RISC-V Debug Specification 1.0** (frozen-hart: no
program buffer; GPRs/CSRs via abstract access, memory via System Bus Access). Its
Debug Transport Module (`arv_dtm`) speaks the *same* DMI transaction over four
different physical links — **JTAG, cJTAG, UART and I2C**. These tools drive the
JTAG, UART and I2C links from a laptop over an ordinary USB adapter; a cJTAG target
is debugged with an external probe that supports IEEE 1149.7 (for example a J-Link).

<p align="center">
  <img src="doc/images/debug-link-model.png"
       alt="The debug link: arvern-tools on the host PC reach over USB to a USB adapter (FTDI/CP210x, USB-ISS, or FT232H), which bridges over JTAG/UART/I2C to the on-chip arv_dtm; the DTM carries DMI to the Debug Module, which controls the aRVern core running your firmware."
       width="720">
</p>

New here? Read **[doc/concepts.md](doc/concepts.md)** first (the mental model),
then pick your adapter in **[doc/adapters.md](doc/adapters.md)**.

## The tools

| Tool | What it does |
|------|--------------|
| **[`arvern-loader`](doc/tools/loader.md)** | flash-and-go: write an ELF/binary, verify, reset the hart into it — one command |
| **[`arvern-cli`](doc/tools/cli.md)** | scriptable run control (halt/resume/step/reset), register/CSR/memory access |
| **[`arvern-gdbserver`](doc/tools/gdbserver.md)** | a GDB Remote Serial Protocol gateway — debug from GDB, CLion, or VS Code |
| **[`arvern-minidebug`](doc/tools/minidebug.md)** | a PySide6 GUI: run control, register/memory/disassembly views, firmware loading |
| **[`arvern_debug`](doc/tools/library.md)** (library) | the layered Python API the tools are built on — usable from your own scripts |

Each tool name links to its detailed reference.

## Transports & adapters at a glance

A chip or FPGA build contains **one** transport (`DTM_TYPE`), and the host adapter
must match it. Any of these USB adapters works:

| Adapter | Transport | Command-line flags |
|---------|-----------|--------------------|
| Generic USB-UART (FT232R, CP210x, …) | UART | `--transport uart` (default) |
| **USB-ISS** (Devantech) | UART | `--transport uart --adapter usb-iss` |
| **USB-ISS** (Devantech) | I2C  | `--transport i2c --adapter usb-iss` |
| **FT232H** (e.g. Adafruit) | UART | `--transport uart` |
| **FT232H** (e.g. Adafruit) | I2C  | `--transport i2c --adapter ft232h` |
| **FT232H** (e.g. Adafruit) | JTAG | `--transport jtag` |
| **J-Link**, or any probe **OpenOCD** supports | JTAG | external — stock RISC-V JTAG DTM, no custom host code |
| **J-Link** | cJTAG (IEEE 1149.7 OScan1) | external — the J-Link in its cJTAG mode: SEGGER Ozone (select cJTAG as the target interface when connecting) or J-Link GDB Server |

Which host software drives each transport:

| Transport (`DTM_TYPE`) | Host tools |
|---|---|
| JTAG (`0`) | OpenOCD (any adapter), J-Link, or arvern-tools (FT232H) |
| UART (`1`) | arvern-tools |
| I2C (`2`) | arvern-tools |
| cJTAG (`3`) | a J-Link in its cJTAG mode (SEGGER Ozone: select cJTAG as the target interface when connecting; or J-Link GDB Server). OpenOCD over cJTAG is not validated; cJTAG support in arvern-tools is planned |

The flags are how the command-line tools (`arvern-loader` / `-cli` / `-gdbserver`)
select the link. The GUIs (`arvern-minidebug` and the `arvern-gdbserver` panel) pick
it from a link dropdown with one entry per transport/adapter pair, the FT232H I2C
link included; the same flags there only *pre-select* it.

`--adapter` defaults to **`auto`**, which *detects* the connected adapter by its
USB id and picks the matching bridge — so usually you only name the `--transport`.
The explicit `--adapter …` above is shown for clarity, and is what you'd pass to
force a choice or disambiguate when several adapters are plugged in. Full wiring,
driver setup, and trade-offs: **[doc/adapters.md](doc/adapters.md)**.

## Release notes

Latest release: **1.0.0**. What changed in each release: [`CHANGELOG.md`](CHANGELOG.md).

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

## 60-second quickstart (UART, the simplest link)

Wire **host TX → DTM RX**, **host RX ← DTM TX**, common **GND** (check first that
the adapter's I/O voltage matches the target's, typically 3.3 V), build the core with
its debug interface enabled and `DTM_TYPE=1`, then:

```bash
arvern-cli info                          # is the link up? what's the hart doing?
arvern-loader fw.elf                     # write + verify + reset & run
arvern-gdbserver --cli                   # GDB server on localhost:3333
```

`arvern-gdbserver` with no arguments opens its control GUI when the `[gui]` extra is
installed, and otherwise starts the headless server.

The port auto-detects in every tool (omit `-p`, or pass `-p auto`): the sole USB
serial device is used, or the candidates are listed if there's more than one. (JTAG
and I2C over an FT232H use no serial port: the first FT232H is opened, and
`-p ftdi://…` picks another.) The UART DTM measures the host baud from a single
`0x80` sync char, so the host chooses the rate, within the range the DTM's clock
allows (see [doc/concepts.md](doc/concepts.md#auto-baud-uart-and-clock-stretch-i2c)).

## Documentation

Read these two first, in order — they're the essentials:

1. **[doc/concepts.md](doc/concepts.md)** — the mental model: DMI over JTAG, cJTAG, UART and I2C,
   the `DTM_TYPE` matching rule, frozen-hart / SBA, why debug is latency-bound.
2. **[doc/adapters.md](doc/adapters.md)** — every supported USB adapter: wiring,
   drivers, how to select it, and bring-up.

Everything else is reference — reach for it when you need it (and the per-tool docs
are linked from the [tools table](#the-tools) above):

| Reference | For |
|-----------|-----|
| **[doc/troubleshooting.md](doc/troubleshooting.md)** | symptom → cause → fix when a link won't come up |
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

`arvern_debug.mock` is a pure-Python DTM that answers the exact wire protocol — the
software analog of the DMI target model in the
[`arv_dtm`](https://github.com/Arvern-Silicon/arvern-ips/tree/main/arv_dtm) block-level
bench (`dmi_slave_model.v`). The suite runs
it in-process and over a real PTY (driving the actual `UartTransport` + pyserial):

```bash
pytest
```

## License

BSD-3-Clause. See [LICENSE](LICENSE).
