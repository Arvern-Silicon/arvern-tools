<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern-loader` — flash-and-go firmware loader

Write a firmware image to the core, verify it, and reset the hart into it — in one
command. Works over UART, I2C and JTAG; see
[../adapters.md](../adapters.md) to select yours.

## Usage

```bash
arvern-loader fw.elf                    # write + verify + reset & run
arvern-loader fw.bin --addr 0x20000000  # raw binary at an address
arvern-loader fw.elf --no-run           # write + verify, leave the hart halted
arvern-loader fw.elf --no-verify        # skip the read-back verify (faster)
arvern-loader fw.elf -b 1000000         # host baud (UART; the DTM auto-measures it)
```

- **ELF** files place each segment at its own load address (auto-detected by
  magic). **Raw binaries** are written at `--addr` (default `0x20000000`).
- Transfers are pipelined where the transport allows and show a progress bar
  (`--no-progress` to silence).
- ELF loading needs the `[elf]` extra (`pyelftools`); raw-binary loading has no
  extra dependency.

## Over I2C / JTAG / USB-ISS

Add the transport/adapter flags from [../adapters.md](../adapters.md):

```bash
arvern-loader --transport i2c --i2c-speed 1000k fw.elf
arvern-loader --transport i2c --adapter ft232h fw.elf
arvern-loader --transport uart --adapter usb-iss -b 400000 fw.elf
arvern-loader --transport jtag fw.elf
```

`--i2c-speed 1000k` needs the DTM clock at 40 MHz or more (`f_clk ≥ 40·f_SCL`);
use `400k` otherwise. JTAG and I2C over an FT232H need no serial port; `-p
ftdi://…` picks an FT232H when several are attached.

## Key options

| Option | Meaning |
|--------|---------|
| `--addr ADDR` | load address for a raw binary (ignored for ELF; default `0x20000000`) |
| `--no-run` | leave the hart halted after loading (default is reset & run) |
| `--no-verify` | skip the read-back verification pass |
| `--no-progress` | no progress bar |
| `-b/--baud` | host baud (UART) |
| `--break-baud` | baud of the UART break re-arm frame (default 300 = a 30 ms break; lower it for a DTM clock below ~35 MHz) |
| `--slow` | disable FTDI fast mode (standard VCP driver) |
| `-t/--timeout` | per-operation timeout, seconds |
| `-v` / `-vv` | verbose / raw-frame logging (UART links) |
| `-p/--port` | serial device (auto-detected if omitted) |

See `arvern-loader --help` for the complete list.

## In a Makefile

The aRVern example apps for the DE0-Nano-SoC reference board (whose default build
is JTAG: `DTM_TYPE=0`, with `PMP_NR=4`) wire the loader into `make` targets, one per
link — a handy template:

```make
run-uart:        ; arvern-loader $(PORT_ARG) $(BAUD_ARG) $<
run-uart-usbiss: ; arvern-loader --transport uart --adapter usb-iss $(BAUD_ARG) $<
run-i2c:         ; arvern-loader --transport i2c --i2c-addr 0x30 --i2c-speed 1000k $<
```

(See the [leds example's Makefile](https://github.com/Arvern-Silicon/arvern-soc/blob/main/fpga/alteral_de0_nano_soc/software/apps/leds/Makefile)
in arvern-soc.) Keep the USB-ISS UART baud modest
(≤ ~400 000) — see the gotchas in [../adapters.md](../adapters.md).
