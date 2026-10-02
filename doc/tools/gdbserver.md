<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern-gdbserver` — GDB / IDE bridge

A GDB **Remote Serial Protocol** gateway: it listens on a TCP port and translates
GDB's requests into DMI operations over your transport. Point GDB, CLion, or
VS Code at it and debug the core like any remote target — source-level stepping,
breakpoints, watchpoints, memory/registers.

## Launching

```bash
arvern-gdbserver                     # no args -> the mini GUI ([gui] extra; else headless)
arvern-gdbserver --cli               # headless server on localhost:3333
arvern-gdbserver --cli --listen 0.0.0.0:3333
arvern-gdbserver --gui               # force the GUI
```

![arvern-gdbserver's control GUI mid-session: the link row (transport, port, baud), the server row (GDB listen address, Trace RSP, Start/Stop), and the RTT row (port 19021, address left to scan, 100 ms poll, Detach) — with the log showing the JTAG link up, GDB attached, and an RTT client connected.](../images/gdbserver.png)

Transport/adapter flags are the same as everywhere (see
[../adapters.md](../adapters.md)), and the serial port auto-detects when `-p` is
omitted or `auto`:

```bash
arvern-gdbserver --cli --transport i2c --i2c-speed 1000k
arvern-gdbserver --cli --transport i2c --adapter ft232h
arvern-gdbserver --cli --transport uart --adapter usb-iss -b 400000
arvern-gdbserver --cli --transport jtag
```

Any argument other than `--gui` starts the headless server. Without the `[gui]`
extra (PySide6), a bare `arvern-gdbserver` says so and starts headless, and
`--gui` exits with the install hint.

The **GUI** (a small control panel, separate from `arvern-minidebug`) gives you a
link picker (one entry per transport/adapter pair, as in minidebug),
port/baud/speed fields, the GDB listen address, a Start/Stop pair, an RTT row
(port / address / poll / Attach), and a live log — handy when you don't want to
remember flags. It persists your link and RTT settings between launches, and
**Trace RSP** toggles packet tracing live, mid-session.

## Connecting a debugger

**Plain GDB:**

```
riscv-none-elf-gdb fw.elf
(gdb) target remote localhost:3333
(gdb) load                # optional; or use arvern-loader first
(gdb) break main
(gdb) continue
```

Use `target remote`: `arvern-gdbserver` does not implement GDB's extended-remote
mode.

### From an IDE (CLion / VS Code)

Both drive the core through `arvern-gdbserver` exactly like a hardware gdbserver:
start the server, then point the IDE's **remote-GDB** config at `localhost:3333`
with a **RISC-V GDB** (for example the xPack `riscv-none-elf-gdb`) and your
firmware `.elf` as the symbol file. GDB reads the architecture from the ELF, so no
`set architecture` is needed.

> **The one real footgun is the firmware build, not the IDE:** `-march`/`-mabi`
> **must match the extensions your core was synthesized with**, or the hardware
> traps on instructions it doesn't implement — for example
> `-march=rv32imc_zbb_zicsr -mabi=ilp32`, or `-mabi=ilp32e` with an `rv32e…` march
> for an RV32E core. A CMake
> cross-toolchain file is the portable way to pin this — it works identically from
> CLion, VS Code (CMake Tools), and a bare `cmake`.

**VS Code** — with the C/C++ extension (`ms-vscode.cpptools`), a `.vscode/launch.json` entry:

```json
{
  "name": "aRVern (gdbserver)",
  "type": "cppdbg",
  "request": "launch",
  "program": "${workspaceFolder}/build/firmware.elf",
  "MIMode": "gdb",
  "miDebuggerPath": "riscv-none-elf-gdb",
  "miDebuggerServerAddress": "localhost:3333",
  "stopAtEntry": true
}
```

**CLion** — `Run ▸ Edit Configurations ▸ + ▸ GDB Remote Debug`, then set **GDB** to
your `riscv-none-elf-gdb` (untick "bundled"), **`target remote` args** to
`tcp:localhost:3333`, **Symbol file** to your `.elf`, and leave Sysroot empty.
(CLion confusingly has *two* things called "toolchain": the global **Toolchains**
setting only supplies the debugger binary here; the **CMake toolchain file** is
what cross-compiles the firmware — don't conflate them.)

## Breakpoints & watchpoints

- **Software breakpoints** — GDB patches the instruction in memory (via SBA). Any
  number, no hardware cost.
- **Hardware breakpoints & watchpoints** — mapped onto the core's **Sdtrig**
  triggers (`Z1` execute, `Z2/3/4` write/read/access). Watchpoints report the
  faulting address to GDB. The number available depends on your core's trigger
  count (the minidebug **Core info…** dialog shows it; from Python,
  `t.dm.trigger_count()` with the hart halted).

## Behavior notes worth knowing

- **Stepping over a `WFI`.** A `WFI` waits for an interrupt, so single-stepping it
  can't "advance one line". `arvern-gdbserver` treats a source-level step onto a
  `WFI` as **run-until-the-next-event**: the core resumes, the interrupt fires,
  and you stop in the handler (or at your breakpoint). This matches how commercial
  probes handle it. If no interrupt is pending it behaves like Continue — press
  Pause to regain control. (A single *instruction* step just advances past the
  `WFI`.)
- **Pause / Ctrl-C** halts the core and reports `SIGINT`, so it always stops for
  you (even mid-run over a resumed `WFI`).
- **`stopcount`** is set while halted so `mcycle`/`minstret` don't drift as you
  step.
- **One client at a time.** The server accepts a single GDB connection; detach (or
  Stop the server) before pointing another tool at the core.
- **`monitor halt`** halts the hart. **`monitor reset` is supported**, and every
  variant (`reset`, `reset halt`, `reset run`) leaves the hart **halted at the
  reset vector**. That is
  deliberate: this is an all-stop debugger, and a running hart desyncs GDB — its
  next abstract read would hit `cmderr=4`. Continue afterwards to run.
- **Set `remotetimeout` in your IDE**, or a slow packet desynchronises the
  session. GDB's default is **2 s**; a packet that chains several DM waits (a
  reset, or halting a hart idling in `wfi`) can exceed it, and GDB then abandons
  the request. The server's late reply lands against the *next* one and every
  reply after is off by one — it never recovers. The signature is unmistakable:

  ```
  Ignoring packet error, continuing...
  warning: unrecognized item "timeout" in "qSupported" response
  "monitor" command not supported by this target.
  ```

  That `timeout` is the server's own `E.timeout waiting for …` being parsed as
  the `qSupported` answer. The reference board's
  [`arvern.gdbinit`](https://github.com/Arvern-Silicon/arvern-soc/blob/main/fpga/alteral_de0_nano_soc/debug/arvern.gdbinit)
  (arvern-soc, DE0-Nano-SoC, whose default build is JTAG: `DTM_TYPE=0`,
  `PMP_NR=4`) sets `remotetimeout 30`, but an IDE that does not source it needs
  `set remotetimeout 30` in `~/.gdbinit`.
- **JTAG is supported natively** (`--transport jtag`, FT232H via MPSSE) — no
  OpenOCD required. OpenOCD remains an option if you prefer it, but note it
  cannot serve RTT for a `riscv` target (see below).

## SEGGER RTT terminal

While this server holds the debug adapter, nothing else can reach the board — so
during an IDE session there would otherwise be no way to see the firmware's
`printf`. `--rtt-port` serves [SEGGER RTT](https://github.com/SEGGERMicro/RTT)
channel 0 on a TCP port alongside the RSP one:

```bash
arvern-gdbserver --cli --rtt-port 19021        # then:  nc localhost 19021
```

| Flag | Default | Meaning |
|---|---|---|
| `--rtt-port` | `0` (off) | TCP port for channel 0. `19021` is SEGGER's own — `JLinkRTTClient` connects there with no arguments |
| `--rtt-addr` | scan | Control-block address; by default SRAM is scanned for the `"SEGGER RTT"` ID |
| `--rtt-poll` | `100` ms | Drain interval — see below |

Reads go over **SBA**, which arbitrates for the data AHB port, so the terminal
works whether the hart is running or halted at a breakpoint. Typing in the
terminal writes the down-channel, so firmware can take commands.

Three things worth knowing:

- **The control block is found by scanning**, because this server never sees your
  ELF (GDB loads that host-side). It only exists once the firmware has run far
  enough to call `SEGGER_RTT_Init()`; before that, attach retries and logs once.
  `--rtt-addr` skips the scan — but the address moves with build options, so an
  `-O0` build may not match an `-O2` one.
- **The poll interval sets the throughput ceiling.** Channel 0 is
  `NO_BLOCK_SKIP`: if the ring fills between polls the *target* discards the
  overflow, and no host setting recovers it. The limit is buffer ÷ interval — a
  512-byte buffer at 100 ms gives ~5 KB/s.
- **Nothing is drained while no client is connected.** Draining is destructive,
  so polling into an empty room would discard output; a terminal connecting later
  receives the backlog instead.

In the GUI, RTT is **manual**: `--rtt-port` only pre-fills the field, and Attach
starts it. Headless, `--rtt-port` starts it automatically — there is nobody to
press a button. Attach/Detach works mid-session without restarting the GDB
server, so the port can be changed without dropping your IDE connection.

> OpenOCD cannot do this for RISC-V: it registers the `rtt setup`/`start`
> commands only for `cortex_m` targets. Only `rtt server`, the bare TCP frontend,
> is global, and on its own it serves nothing.

## Debugging the RSP link

`--trace` prints every GDB↔server packet — the fastest way to see what a
misbehaving IDE is actually asking for:

```bash
arvern-gdbserver --cli --trace
```

## Performance

Interactive stepping is **latency-bound** — a low-latency adapter (USB-ISS,
FT232H) feels dramatically snappier than a Full-Speed FTDI VCP, regardless of
baud. Build firmware with `-Og`/`-O2` (fewer instructions per source line = fewer
single-steps).
