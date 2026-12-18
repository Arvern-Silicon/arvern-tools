<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern-loader` — firmware loader

Writes a firmware image to the target's memory, verifies it and resets the hart into
it, in one command. It works over UART, I2C and JTAG: see
[../adapters.md](../adapters.md) for the adapter.

## Usage

```bash
arvern-loader fw.elf                    # write + verify + reset & run
arvern-loader fw.bin --addr 0x20000000  # raw binary at an address
arvern-loader fw.elf --no-run           # write + verify, leave the hart halted
arvern-loader fw.elf --no-verify        # skip the read-back verify (faster)
arvern-loader fw.elf -b 1000000         # host baud (UART; the DTM auto-measures it)
```

- An **ELF** file (recognised by its magic number) is loaded segment by segment at
  its load addresses, and the hart starts at the ELF **entry point**: after the
  load, the hart is reset so that the peripherals start from their reset state,
  then halted, given `e_entry` as its PC, and resumed. With `--no-run` it is left
  halted with its PC at `e_entry`, without a reset (the peripherals keep their
  state). A **raw binary** is written at `--addr` (default `0x20000000`); the hart is
  then reset and runs from the core's reset vector.
- Transfers are pipelined where the transport allows and show a progress bar
  (`--no-progress` hides it).
- ELF loading needs the `[elf]` extra (`pyelftools`); raw-binary loading has no
  extra dependency.

## Over I2C / JTAG / USB-ISS

Add the transport/adapter flags from [../adapters.md](../adapters.md):

```bash
arvern-loader --transport i2c --i2c-speed 400k fw.elf
arvern-loader --transport i2c --adapter ft232h fw.elf
arvern-loader --transport uart --adapter usb-iss -b 400000 fw.elf
arvern-loader --transport jtag fw.elf
```

## Key options

| Option | Meaning |
|--------|---------|
| `--addr ADDR` | load address for a raw binary (ignored for ELF; default `0x20000000`) |
| `--no-run` | leave the hart halted after loading, with its PC at the ELF entry point |
| `--no-verify` | skip the read-back verification pass |
| `--no-progress` | no progress bar |
| `-b/--baud` | host baud (UART) |
| `--break-baud` | baud rate of the UART break (default 300: a 30 ms break; lower it for a DTM clock below about 35 MHz) |
| `--slow` | disable FTDI fast mode (standard VCP driver) |
| `-t/--timeout` | per-operation timeout, seconds |
| `-v` / `-vv` | verbose / raw-frame logging (UART links) |
| `-p/--port` | serial device (auto-detected if omitted) |

See `arvern-loader --help` for the complete list.

## In a Makefile

The example apps of the DE0-Nano-SoC board in `arvern-soc` call the loader from
`make` targets, one per link:

```make
run-uart:        ; arvern-loader $(PORT_ARG) $(BAUD_ARG) $<
run-uart-usbiss: ; arvern-loader --transport uart --adapter usb-iss $(BAUD_ARG) $<
run-i2c:         ; arvern-loader --transport i2c --i2c-addr 0x30 --i2c-speed 400k $<
```

The default target, `run`, is `run-jtag`, which passes `--transport jtag --jtag-freq
$(JTAG_FREQ)`; the serial targets above need a build with the matching `DTM_TYPE`.
See the [`demo_leds` Makefile](https://github.com/Arvern-Silicon/arvern-soc/blob/main/fpga/alteral_de0_nano_soc/software/apps/demo_leds/Makefile)
in `arvern-soc`. Keep the USB-ISS UART baud rate at or below about 400 000 (see
[../adapters.md](../adapters.md)).
