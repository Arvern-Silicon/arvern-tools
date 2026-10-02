<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern-cli` — scriptable run control

A command-per-operation CLI for run control, register/CSR access, and memory
read/write. Ideal for scripts, CI, and quick pokes. Works over UART, I2C and JTAG.

## Commands

```bash
arvern-cli info                          # DMI link + hart status (dmstatus, priv, ...)
arvern-cli halt                          # halt the hart
arvern-cli resume                        # resume
arvern-cli step                          # single-step one instruction
arvern-cli reset                         # system reset (ndmreset), hart runs
arvern-cli reset --halt                  # reset and halt at the reset vector
arvern-cli regs                          # dump x0..x31 + pc
arvern-cli reg  5                        # read  x5
arvern-cli reg  5 0xcafef00d             # write x5
arvern-cli csr  0x300                    # read  mstatus
arvern-cli csr  0x300 0x1800             # write mstatus
arvern-cli read  0x20000000 64           # hexdump 64 bytes (SBA)
arvern-cli read  0x20000000 --dump       # hexdump even a single word
arvern-cli write 0x20000000 0xdeadbeef   # write a word (SBA)
arvern-cli write 0x20000000 1 2 3 --bytes  # write bytes instead of words
arvern-cli load  fw.elf --run            # load an image, then reset & run
```

Each invocation opens the link, runs one command, and closes — so it's stateless
and safe to script.

**Register and CSR commands need a halted hart**: they go through the Debug
Module's *abstract* access, which is only serviced while halted. If the hart is
running, `arvern-cli` halts it first, says so on stderr, and leaves it halted —
`resume` when done. **Memory does not** — `read`/`write` go over the System Bus Access port,
which arbitrates with the hart for the data bus, so you can inspect and poke RAM
while the core runs. `info`/`reset` need no halt either. (`load` still halts
first: writing code under a running core is not something you want to do by
accident.)

## Transport & port

The global flags come *before* the subcommand:

```bash
arvern-cli -p /dev/cu.usbserial-XX info
arvern-cli --transport i2c --i2c-speed 1000k regs
arvern-cli --transport jtag info
arvern-cli --transport uart --adapter usb-iss halt
```

Omit `-p` to auto-detect the sole USB serial port (JTAG and I2C over an FT232H
need none). `--slow` disables FTDI fast mode and `--break-baud` sets the UART break
length (see [../concepts.md](../concepts.md#auto-baud-uart-and-clock-stretch-i2c)).
See [../adapters.md](../adapters.md) for the adapter-specific flags.

## Debugging the link itself

`-v` logs at INFO, `-vv` logs the **raw frames** on UART links (direct serial and
USB-ISS serial mode; on I2C and JTAG, link setup only) — invaluable when a
transport misbehaves:

```bash
arvern-cli -vv info
```

## Scripting example

```bash
#!/usr/bin/env bash
set -e
arvern-cli halt
arvern-cli write 0x20000000 0x00000013     # patch a NOP at 0x20000000
arvern-cli regs                            # inspect x0..x31 + pc
arvern-cli resume
```

For anything richer than one-shot commands, use the Python library
([library.md](library.md)) — it keeps the link open and is far faster for loops.
