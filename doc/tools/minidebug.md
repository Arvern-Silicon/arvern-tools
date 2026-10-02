<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern-minidebug` — the GUI

A PySide6 desktop debugger: run control, register / memory / disassembly views,
source view, breakpoints & watchpoints, and firmware loading — all without
touching a command line. Needs the `[gui]` extra.

```bash
pip install '.[gui]'
arvern-minidebug                     # open the window, pick a link, Connect
arvern-minidebug fw.elf              # pre-fill the Load tab with an image
```

![arvern-minidebug connected to the in-process mock target and halted: run control with the live pc across the top, the C & Assembler view interleaving source with disassembly and the PC line highlighted (left), and the Memory tab (right) showing the watch table with five firmware globals resolved to their symbol names and polled live, the ELF variable list, and a hex dump.](../images/minidebug.png)

## The connection bar

A **link picker** with five entries, one per transport/adapter pair, each mapping
to a synthesized DTM build (see [../concepts.md](../concepts.md)), plus a
`mock (no hardware)` port for trying the GUI without a board:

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

Pick the link, choose the port (Refresh re-scans; it auto-selects a newly attached
dongle), set baud or I2C address/speed, and hit **Connect**. The bar shows a live
status dot — green connected, amber connecting, **red on a failed connect**. Your
last link config is remembered across launches.

You can also pre-select a link from the command line (handy from a Makefile):

```bash
arvern-minidebug --transport uart --adapter usb-iss -b 400000 fw.elf
arvern-minidebug --transport i2c --i2c-addr 0x30 --i2c-speed 1000k fw.elf
arvern-minidebug --transport i2c --adapter ft232h fw.elf
arvern-minidebug --transport jtag --jtag-freq 15e6 fw.elf
arvern-minidebug -v fw.elf            # -v/-vv: log DMI detail into the log pane
```

`--adapter` is folded into the pre-selected item: `uart` + `usb-iss` selects
**UART (USB-ISS)**, `i2c` + `ft232h` selects **I2C (FT232H)**.

The window size and both splitter positions are remembered too, so the layout you
set up is the one you get back.

## What's in the window

**Run control** sits across the top — Halt / Resume / Step / Reset, halt-on-reset,
and the live **pc**. The pc is here rather than only in the Registers tab because
it is the one value you watch continuously while stepping, and it must not need a
tab switch to see.

**Code / source** fills the left: disassembly (needs `[gui]`'s capstone) and, with
DWARF (`-g`) firmware, an interleaved C & Assembler view. Double-click a line to
toggle a breakpoint. The log pane sits below it; both splitters are draggable and
persisted.

The right-hand side is a tab stack:

| Tab | What it does |
|---|---|
| **Registers** | `x0`–`x31` + `pc`, editable in place |
| **Memory** | hexdump/edit any range over SBA, pick access width — plus the watch table and the ELF variable list (below) |
| **Navigate** | jump the code view to any function from the ELF |
| **CSRs** | every CSR the core implements, by section (trap, NMI & bus error, aRVern, counters, PMP, triggers, debug, IDs, supervisor), decoded; registers this build lacks are hidden after a read. Double-click a value to write it (hart halted; greyed values are read-only); it is read back so WARL fields show what the core kept |
| **RTT** | SEGGER RTT terminal (below) |
| **Load** | pick an ELF/binary, verify, and run |

The whole debug link runs on a worker thread, so the window stays responsive
during blocking I/O.

### Watching variables live, without halting

The Memory tab holds a watch table: address, name, size, **break on** (r/w/rw via
Sdtrig triggers) and **live**. Right-click a symbol in the variable list to add
it; the size follows the access width you picked.

The *live* column polls the value over **SBA**, which arbitrates for the data AHB
port — so values update **while the hart runs**, with no halt and no breakpoint.
Changed values flash, alternating shades so consecutive changes stay visible. The
value cell is editable, and writes work while running too.

`break on` is independent: it consumes a hardware trigger and stops the core.
Cells grey out when no trigger is free, or while the hart is running (arming a
trigger needs a halt).

### RTT terminal

![the RTT tab: Attach/Detach, an auto-resolved control-block address, a poll interval, the firmware's printf output streaming in, and a send box for the host-to-target down-channel.](../images/minidebug-rtt.png)

Press **Attach** once the firmware is running and its `printf` appears here,
without halting the core. The control-block address comes from the loaded ELF's
`_SEGGER_RTT` symbol, falling back to an SRAM scan, so there is normally nothing
to configure. The send box writes the down-channel, so firmware can take commands.

The session is dropped automatically on disconnect and on firmware load — the
control block lives in `.bss`, which the loader overwrites.

> Only one RTT consumer per target: draining advances `RdOff` destructively, so
> this tab and `arvern-gdbserver --rtt-port` would steal bytes from each other.
> They cannot both run anyway — only one host can hold the adapter.

## Tips

- Build firmware with `-g` for the source view, and `-Og`/`-O2` for snappier
  stepping (fewer instructions per line).
- Interactive feel is dominated by adapter latency, not baud.
- **Core info…** names the Arvern Silicon `mvendorid`, the aRVern `marchid` and, on a
  JTAG link, an Arvern Silicon IDCODE. Its **Copy** button puts the ISA,
  implementation fields, IDs, tool version and link settings on the clipboard as
  plain text — paste it straight into a bug report.
- Tick **Debug log** under the log pane to route tracebacks and per-DMI-op detail
  into the window, instead of hunting for them on a terminal you may not have.
