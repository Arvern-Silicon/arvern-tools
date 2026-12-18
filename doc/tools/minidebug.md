<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern-minidebug` — the GUI

A PySide6 desktop debugger: run control, register, memory and disassembly views,
source view, breakpoints and watchpoints, and firmware loading. It needs the `[gui]`
extra.

```bash
pip install '.[gui]'
arvern-minidebug                     # open the window, pick a link, Connect
arvern-minidebug fw.elf              # pre-fill the Load tab with an image
```

![arvern-minidebug connected to the in-process mock target and halted: run control with the live pc across the top, the C & Assembler view interleaving source with disassembly and the PC line highlighted (left), and the Memory tab (right) showing the watch table with five firmware globals resolved to their symbol names and polled live, the ELF variable list, and a hex dump.](../images/minidebug.png)

## The connection bar

A **link selector** with five entries, one per transport/adapter pair, and a port
list that includes `mock (no hardware)`, to try the GUI without a board. The entry must match the
DTM of the build (see [../concepts.md](../concepts.md)):

| Picker item | Transport | Adapter |
|-------------|-----------|---------|
| **UART** | UART | direct serial / FTDI (a plain COM port: it cannot drive a USB-ISS) |
| **UART (USB-ISS)** | UART | USB-ISS in serial mode |
| **I2C (USB-ISS)** | I2C | USB-ISS |
| **I2C (FT232H)** | I2C | FT232H via MPSSE (selected by USB id — no port needed) |
| **JTAG (FT232H)** | JTAG | FT232H via MPSSE (selected by USB id — no port needed) |

For the two FT232H items the port box is ignored unless it holds a pyftdi
`ftdi://…` URL (to pick one FT232H among several). A cJTAG build (`DTM_TYPE=3`) is
not driven by these tools; see [../adapters.md](../adapters.md#j-link-cjtag).

Select the link, choose the port (**Refresh** scans again and selects a newly
attached adapter), set the baud rate or the I2C address and speed, and click
**Connect**. A status dot shows the state: green when connected, amber while
connecting, **red after a failed connection**. The last link settings are kept
between launches.

The link can also be pre-selected from the command line, for instance from a Makefile:

```bash
arvern-minidebug --transport uart --adapter usb-iss -b 400000 fw.elf
arvern-minidebug --transport i2c --i2c-addr 0x30 --i2c-speed 400k fw.elf
arvern-minidebug --transport i2c --adapter ft232h fw.elf
arvern-minidebug --transport jtag --jtag-freq 15e6 fw.elf
arvern-minidebug -v fw.elf            # -v/-vv: log DMI detail into the log pane
```

`--transport` and `--adapter` together select the entry: `uart` + `usb-iss` selects
**UART (USB-ISS)**, `i2c` + `ft232h` selects **I2C (FT232H)**. `--break-baud` sets the
baud of the UART auto-baud break, as for the other tools: the break lasts 9/BAUD seconds
(300, about 30 ms, by default), and a slow DTM clock needs a lower value.

The window size and both splitter positions are kept too.

## Window contents

**Run control** is at the top: Halt, Resume, Step, Reset, halt-on-reset and the
current **pc**, which stays visible while stepping whatever tab is open.

**Code and source** are on the left: disassembly and, for firmware built with DWARF
(`-g`), an interleaved C and assembler view. Double-click a line to toggle a
breakpoint. The log pane is below.

The right-hand side is a tab stack:

| Tab | What it does |
|---|---|
| **Registers** | `x0`–`x31` (`x0`–`x15` on an RV32E core) + `pc`, editable in place |
| **Memory** | hexdump/edit any range over SBA, pick access width — plus the watch table and the ELF variable list (below) |
| **Navigate** | jump the code view to any function from the ELF |
| **CSRs** | every CSR the core implements, by section (trap, NMI & bus error, aRVern, counters, PMP, triggers, debug, IDs, supervisor), decoded; registers this build lacks are hidden after a read. Double-click a value to write it (hart halted; greyed values are read-only); it is read back so WARL fields show what the core kept |
| **RTT** | SEGGER RTT terminal (below) |
| **Load** | pick an ELF/binary, verify, and run |

The window stays responsive during long operations (the debug link runs on a
worker thread).

**Reset** and **Load** clear all breakpoints and break-on watchpoints (a reset
wipes the trigger registers); set them again afterwards. Software breakpoints are
first replaced by their original instructions, so none remains in memory.

If the link stops answering while the core runs (adapter unplugged, board powered
off), status polling stops, the hart badge goes blank and the status line reads
*link lost*: press **Disconnect**, which always succeeds, then reconnect. Closing
the window also disconnects, after the operation in progress has finished.

### Watching variables live, without halting

The Memory tab holds a watch table: address, name, size, **break on** (r/w/rw via
Sdtrig triggers) and **live**. Right-click a symbol in the variable list to add
it; the size follows the access width you picked.

The **live** column polls the value over **SBA**, so values update **while the hart
runs**. A changed value flashes, in alternating shades so that consecutive changes
stay visible. The value cell is editable, also while the hart runs.

**break on** is independent of **live**: it uses a hardware trigger and stops the
core. Its cells are greyed when no trigger is free, or while the hart runs (arming a
trigger needs a halted hart).

### RTT terminal

![the RTT tab: Attach/Detach, an auto-resolved control-block address, a poll interval, the firmware's printf output streaming in, and a send box for the host-to-target down-channel.](../images/minidebug-rtt.png)

Press **Attach** once the firmware is running: its `printf` output appears here,
without halting the core. The control-block address comes from the `_SEGGER_RTT`
symbol of the loaded ELF, or from an SRAM scan when there is none, so nothing needs
configuring. The send box writes to the down channel, so the firmware can receive
commands.

The session ends on disconnect and on a firmware load: the control block is in
`.bss`, which the load overwrites.

> This tab and `arvern-gdbserver --rtt-port` cannot run together: only one program
> can hold the adapter.

## Tips

- Build firmware with `-g` for the source view, and with `-Og` or `-O2` for faster
  stepping (fewer instructions per line).
- Stepping speed depends on the adapter's latency, not on the baud rate (see
  [../concepts.md](../concepts.md)).
- **Core info…** decodes the `mvendorid` (Arvern Silicon), the `marchid` (aRVern)
  and, on a JTAG link, the IDCODE. Its **Copy** button copies the ISA, the
  implementation fields, the IDs, the tool version and the link settings as plain
  text, for a bug report.
- Tick **Debug log** under the log pane to show tracebacks and the detail of each DMI
  operation in the window instead of on the terminal.
