<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern-cli` — scriptable run control

One command per operation: run control, register and CSR access, memory read and
write. It suits scripts, CI and quick checks, and works over UART, I2C and JTAG.

## Commands

```bash
arvern-cli info                          # DMI link + hart status (DM version, dmstatus, IDCODE on JTAG)
arvern-cli halt                          # halt the hart
arvern-cli resume                        # resume
arvern-cli step                          # single-step one instruction
arvern-cli reset                         # system reset (ndmreset), hart runs
arvern-cli reset --halt                  # reset and halt at the reset vector
arvern-cli regs                          # dump the GPRs (x0..x31, x0..x15 on RV32E) + pc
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

Each invocation opens the link, runs one command and closes the link: no state is
kept between commands. `load --run` starts the image from the reset vector, whereas
[`arvern-loader`](loader.md) starts an ELF at its entry point.

**Register and CSR commands need a halted hart**: they use the Debug Module's
abstract commands, which work only on a halted hart. If the hart is running,
`arvern-cli` halts it first, says so on stderr and leaves it halted: run `resume`
afterwards. **Memory commands do not**: `read` and `write` use System Bus Access,
which arbitrates with the hart for the data bus, so memory can be read and written
while the core runs. `info` and `reset` need no halt either. `load` halts the hart
first, so that code is never overwritten under a running core by accident.

`reg` takes an index 0..31 and `csr` a 12-bit address (0..0xfff), in decimal or
`0x` hex; an out-of-range value is rejected before the link is opened.

## Transport & port

The global flags come *before* the subcommand:

```bash
arvern-cli -p /dev/cu.usbserial-XX info
arvern-cli --transport i2c --i2c-speed 400k regs
arvern-cli --transport jtag info
arvern-cli --transport uart --adapter usb-iss halt
```

Omit `-p` to use the only USB serial port (JTAG and I2C over an FT232H need none);
with `--adapter usb-iss` or `--adapter generic`, only ports of that kind are
considered. An explicit `-p` also selects the adapter, from the port's USB IDs, so
other connected adapters cause no ambiguity. `--slow` disables FTDI fast mode and `--break-baud` sets the UART break
length (see [../concepts.md](../concepts.md#auto-baud-uart-and-clock-stretch-i2c)).
See [../adapters.md](../adapters.md) for the adapter-specific flags.

## Debugging the link itself

`-v` logs at INFO; `-vv` logs the **raw frames** on UART links (direct serial and
USB-ISS serial mode; on I2C and JTAG, link set-up only):

```bash
arvern-cli -vv info
```

## Scripting example

```bash
#!/usr/bin/env bash
set -e
arvern-cli halt
arvern-cli write 0x20000000 0x00000013     # patch a NOP at 0x20000000
arvern-cli regs                            # inspect the GPRs + pc
arvern-cli resume
```

For more than single commands, use the Python library ([library.md](library.md)):
it keeps the link open, which is much faster in loops.
