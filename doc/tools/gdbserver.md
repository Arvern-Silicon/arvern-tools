<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern-gdbserver` — GDB / IDE bridge

A GDB **Remote Serial Protocol** server: it listens on a TCP port and translates
GDB's requests into DMI operations on the selected transport. GDB, CLion or VS Code
then debug the core like any remote target: source-level stepping, breakpoints,
watchpoints, memory and registers.

## Launching

```bash
arvern-gdbserver                     # no args -> the mini GUI ([gui] extra; else headless)
arvern-gdbserver --cli               # headless server on localhost:3333
arvern-gdbserver --cli --listen 0.0.0.0:3333   # reachable from the network (see below)
arvern-gdbserver --gui               # force the GUI
```

> **No authentication.** Anyone who can connect to the GDB port can read and
> write target memory and run code on it. Keep the default `localhost` unless the
> network is trusted; binding any other address logs a warning. For remote use,
> prefer an SSH tunnel to a `localhost` server.

![arvern-gdbserver's control GUI mid-session: the link row (transport, port, baud), the server row (GDB listen address, Trace RSP, Start/Stop), and the RTT row (port 19021, address left to scan, 100 ms poll, Detach) — with the log showing the JTAG link up, GDB attached, and an RTT client connected.](../images/gdbserver.png)

The transport and adapter flags are those of every tool (see
[../adapters.md](../adapters.md)), and the serial port is detected when `-p` is
omitted:

```bash
arvern-gdbserver --cli --transport i2c --i2c-speed 400k
arvern-gdbserver --cli --transport i2c --adapter ft232h
arvern-gdbserver --cli --transport uart --adapter usb-iss -b 400000
arvern-gdbserver --cli --transport jtag
```

Any argument other than `--gui` starts the headless server. Without the `[gui]`
extra (PySide6), a bare `arvern-gdbserver` says so and starts headless, and
`--gui` exits with the install hint.

The **GUI** (a small control panel, separate from `arvern-minidebug`) has a link
selector (one entry per transport/adapter pair, as in minidebug), port, baud and
speed fields, the GDB listen address, Start and Stop buttons, an RTT row (port,
address, poll interval, Attach) and a log. It keeps the link and RTT settings
between launches, and **Trace RSP** toggles packet tracing during a session.

## Connecting a debugger

**Plain GDB:**

```
riscv-none-elf-gdb fw.elf
(gdb) target remote localhost:3333
(gdb) load                # optional; or use arvern-loader first
(gdb) break main
(gdb) continue
```

`target extended-remote localhost:3333` also works: the server answers the `!`
packet as unsupported, which GDB accepts, and attach, `load`, `continue` and `detach`
behave as with `target remote`. Do not use `run`, `start` or `attach <pid>`: the
server has no `vRun`, `R` or `vAttach`, and GDB sends `R` without waiting for its
reply. Use `monitor reset halt` to restart the program.

### From an IDE (CLion / VS Code)

Both use `arvern-gdbserver` like any other GDB server: start the server, then
point the IDE's **remote-GDB** configuration at `localhost:3333`
with a **RISC-V GDB** (for example the xPack `riscv-none-elf-gdb`) and your
firmware `.elf` as the symbol file. The board pages give the complete VS Code and
CLion configurations:
[DE0-Nano-SoC](https://arvern-silicon.com/docs/soc/de0_ide/),
[Tang Console 138K](https://arvern-silicon.com/docs/soc/tang_ide/).
GDB takes the architecture from the ELF and from the server's target description
(`qXfer:features`, `riscv:rv32`), so the `set architecture riscv:rv32` those
configurations send is harmless but not required.

> **The firmware's `-march`/`-mabi` must match the extensions the core was
> synthesised with**, or the core traps on instructions it does not implement: for
> example `-march=rv32imc_zbb_zicsr -mabi=ilp32`, or `-mabi=ilp32e` with an `rv32e…`
> march for an RV32E core. A CMake cross-toolchain file sets them once for CLion,
> VS Code (CMake Tools) and command-line `cmake`.

In CLion, the global **Toolchains** setting supplies only the debugger binary; the
**CMake toolchain file** cross-compiles the firmware.

## Breakpoints & watchpoints

- **Software breakpoints**: unlimited, and they use no trigger. The server inserts an
  `ebreak` (or `c.ebreak` for a compressed instruction) through system bus access
  and keeps the original instruction (`Z0`):
  - Memory reads (`x`, disassembly views, `compare-sections`) show the original
    code, not the `ebreak`.
  - A write over a breakpoint, such as a GDB `load`, updates the saved instruction,
    so removing the breakpoint restores the new code.
  - When the session ends without a `detach` (GDB killed, cable pulled, server
    stopped), the original code is restored. If GDB vanished while the program ran,
    it is restored without halting the core.
  - Memory that ignores or rejects writes (ROM, flash) makes GDB report that the
    breakpoint cannot be inserted. Use `hbreak` there, or describe the ROM with
    `--memory-map` (below) so that GDB uses a hardware breakpoint by itself.
  - With instruction and data caches, the inserted `ebreak` must reach the
    instruction fetch. See [Caches and the debugger](../troubleshooting.md#caches-and-the-debugger).
- **Hardware breakpoints & watchpoints** — mapped onto the core's **Sdtrig**
  triggers (`Z1` execute, `Z2/3/4` write/read/access). Watchpoints report the
  accessed address to GDB. The number available depends on your core's trigger
  count (the minidebug **Core info…** dialog shows it; from Python,
  `t.dm.trigger_count()` with the hart halted).

### Breakpoints in ROM: `--memory-map`

`--memory-map` tells GDB which address ranges are ROM. For a `break` in those ranges GDB then
uses a hardware breakpoint (its `breakpoint auto-hw` setting, on by default), and
an `ebreak` everywhere else: `hbreak` is not needed. The spec is `TYPE:START+SIZE` entries, `TYPE` being `rom` or `ram`,
separated by commas, or `@FILE` with one entry per line and `#` comments:

```bash
# chip_example (arvern-soc/asic): the 32 KB boot ROM at 0x2000_0000
arvern-gdbserver --cli --memory-map rom:0x20000000+32K
```

- Only the `rom` entries matter. Every address that is not listed is reported to GDB
  as `ram`, so peripherals and other memory stay reachable, as they are without a map
  (GDB refuses accesses outside a memory map).
- `info mem` in GDB shows the map it received.
- Each ROM breakpoint uses one of the core's triggers, so a core with few triggers
  runs out sooner. GDB then reports that it cannot insert the breakpoint.
- The SoC examples with a ROM are `chip_example` and `chip_example_extmem` in
  `arvern-soc/asic` (`0x2000_0000`, 32 KB). The FPGA boards have none: their program
  memory is writable, so they need no map.
- The control GUI has no field for it: pass `--memory-map` on the command line
  together with `--gui`, and it applies to every Start.

## Behaviour notes

- **Stepping over a `WFI`.** A `WFI` waits for an interrupt, so a source-level step
  cannot advance by one line. `arvern-gdbserver` treats a source-level step onto a
  `WFI` as **run until the next event**: the core resumes, the interrupt fires, and
  execution stops in the handler or at a breakpoint. If no interrupt arrives, the
  step behaves like Continue: press Pause to regain control. A single instruction
  step advances past the `WFI`.
- **Pause / Ctrl-C** halts the core and reports `SIGINT`, including during a step
  over a `WFI`.
- **`stopcount`** is set while the hart is halted, so `mcycle` and `minstret` do not
  advance as you step. The server does not change `stoptime`: it resets to 1 (core
  1.1.0 and later), so `mtime` also freezes while halted when the SoC wires
  `dbg_stoptime_o` to its timer.
- **One client at a time.** The server accepts a single GDB connection; detach (or
  Stop the server) before pointing another tool at the core.
- **Detach lets the program run.** `detach` disarms the server's hardware
  breakpoints/watchpoints and resumes the hart. If GDB disappears without
  detaching, the server still disarms them (briefly halting a running hart to do
  so, then letting it run on), and every new connection starts by clearing all
  triggers, so a crashed session cannot leave stray breakpoints behind. The server
  also restores the original code under its software breakpoints
  ([Breakpoints & watchpoints](#breakpoints--watchpoints)).
- **RV32E cores** get a target description with only `x0`–`x15`, which GDB
  recognises as RV32E.
- **`monitor reset`**, in every variant (`reset`, `reset halt`, `reset run`), leaves
  the hart **halted at the reset vector**: GDB reads registers after a monitor
  command, which needs a halted hart (on a running hart the read fails with
  `cmderr=4`). Use Continue to run. **`monitor halt`** halts the hart.
- **Set `remotetimeout` in your IDE** (`set remotetimeout 30` in `~/.gdbinit`). GDB's
  default is 2 s; a packet that needs several Debug Module waits (a reset, or halting
  a hart idle in `wfi`) can exceed it, and the session then desynchronises for good
  ("Ignoring packet error, continuing..."). Symptoms, cause and check:
  [troubleshooting](../troubleshooting.md#gdbide-ignoring-packet-error--the-session-desynchronised).
- **JTAG needs no OpenOCD** (`--transport jtag`, FT232H through MPSSE). OpenOCD can be
  used instead, but it cannot serve RTT for a `riscv` target (see below).

## SEGGER RTT terminal

While the server holds the debug adapter, no other tool can reach the board. To
show the firmware's `printf` output during an IDE session, `--rtt-port` serves
[SEGGER RTT](https://github.com/SEGGERMicro/RTT) channel 0 on a second TCP port:

```bash
arvern-gdbserver --cli --rtt-port 19021        # then:  nc localhost 19021
arvern-gdbserver --cli --rtt-port 0.0.0.0:19021   # expose it to the network too
```

| Flag | Default | Meaning |
|---|---|---|
| `--rtt-port` | `0` (off) | `[HOST:]PORT` for channel 0. `19021` is SEGGER's port: `JLinkRTTClient` connects to it without arguments. Binds to `localhost` unless a host is given, independently of `--listen` |
| `--rtt-addr` | scan | Control-block address; by default SRAM is scanned for the `"SEGGER RTT"` ID |
| `--rtt-poll` | `100` ms | Poll interval (see below) |

RTT uses **SBA**, so the terminal works whether the hart is running or halted.
Text typed in the terminal is written to the down channel, so the firmware can
receive commands.

- **The control block is found by scanning**, because the server does not have the
  ELF (GDB reads it on the host). It only exists once the firmware has run far
  enough to call `SEGGER_RTT_Init()`; before that, attach retries and logs once.
  `--rtt-addr` skips the scan — but the address moves with build options, so an
  `-O0` build may not match an `-O2` one.
- **The poll interval limits the throughput.** Channel 0 is
  `NO_BLOCK_SKIP`: if the ring fills between polls the *target* discards the
  overflow, and no host setting recovers it. The limit is buffer ÷ interval — a
  512-byte buffer at 100 ms gives ~5 KB/s.
- **The buffer is not read while no client is connected.** Reading removes the
  data, so it would be lost; a terminal that connects later receives what the buffer
  holds.

In the GUI, RTT is **manual**: `--rtt-port` only pre-fills the field, and Attach
starts it. In headless mode, `--rtt-port` starts it. Attach/Detach works mid-session without restarting the GDB
server, so the port can be changed without closing the IDE connection.

> OpenOCD cannot do this for RISC-V: it has no `rtt setup` / `rtt start` commands
> for `riscv` targets.

## Debugging the RSP link

`--trace` prints every packet between GDB and the server, which shows what an IDE
requests:

```bash
arvern-gdbserver --cli --trace
```

## Performance

Stepping speed depends on the adapter's USB latency, not on the baud rate: see
[../concepts.md](../concepts.md). Firmware built with `-Og` or `-O2` has fewer
instructions per source line, and so needs fewer single steps.
