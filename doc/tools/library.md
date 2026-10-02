<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern_debug` — the Python library

Every tool is a thin front-end over `arvern_debug`. Use it directly when you want
to script the core, run automated tests, or build your own front-end. It keeps the
link open across calls, so it's far faster than shelling out to `arvern-cli` in a
loop.

## Opening a link

`Target` is the top-level handle. Open it for your transport:

```python
from arvern_debug import Target

# UART (direct serial / FTDI)
t = Target.open_uart("/dev/cu.usbserial-XXXX", baud=1_000_000)

# UART via a USB-ISS in serial mode
t = Target.open_uart("/dev/cu.usbmodemXXXX", baud=400_000, adapter="usb-iss")

# I2C via a USB-ISS (default) or an FT232H MPSSE (target_addr = the DTM's I2C_ADDR)
t = Target.open_i2c("/dev/cu.usbmodemXXXX", target_addr=0x30, speed="1000k")  # 1000k: DTM clock >= 40 MHz
t = Target.open_i2c("ftdi://ftdi:232h/1", adapter="ft232h", speed="400k")

# JTAG via an FT232H MPSSE
t = Target.open_jtag("ftdi://ftdi:232h/1", frequency=1_000_000)

# No hardware — the in-process mock DTM
t = Target.open_mock()
```

Or dispatch generically (what the tools do):

```python
t = Target.open_link("i2c", port="/dev/cu.usbmodemXXXX", i2c_speed="1000k")
```

## Run control, registers, memory

```python
t.halt()
t.is_halted()                 # True
t.pc()                        # program counter
t.read_reg(5)                 # x5
t.write_reg(5, 0xcafef00d)
hex(t.read_word(0x20000000))  # one word via SBA
t.read_mem(0x20000000, 64)    # bytes
t.reset_halt()                # ndmreset, halted at the reset vector
t.step()                      # needs a halted hart
t.resume()
t.reset()                     # ndmreset, then run
t.info()                      # {'dm_version', 'dmstatus', 'halted', ...}
t.close()
```

## Loading firmware

```python
t.load_elf("fw.elf", verify=True)     # segments at their load addresses
t.reset()                             # run it
```

## Dropping to the Debug Module

`t.dm` is the `DebugModule` — the layer below `Target`, for lower-level work
(abstract commands, SBA, triggers, `dtmcs`/`dmstatus`, single-step primitives):

```python
t.dm.dmstatus()
t.dm.sba_write32(0x80000000, 0xdeadbeef)
t.dm.sba_read32(0x80000000)
```

## Testing without hardware

`arvern_debug.mock` is a pure-Python DTM that answers the exact wire protocol.
`Target.open_mock()` gives you the whole stack in-process — the same object your
tools use, with no serial port. The test suite also drives the *real*
`UartTransport` over a PTY against this mock, so the byte-level framing is
exercised too.

```python
t = Target.open_mock()
t.halt()
assert t.is_halted()
```

## SEGGER RTT

`arvern_debug.rtt` is the host half of the RTT protocol, Qt-free and usable
against any object exposing `read_word`/`write_word`/`read_mem`/`write_mem` --
a real `Target`, or a stub in tests:

```python
from arvern_debug.rtt import RttSession

rtt = RttSession.attach(target)          # scans SRAM for the "SEGGER RTT" block
print(rtt.summary())                     # geometry: buffers, sizes, mode
while True:
    data = rtt.read()                    # drain up-channel 0 (advances RdOff)
    if data:
        print(data.decode("utf-8", "replace"), end="")
    rtt.write(b"3\n")                    # host -> target, down-channel 0
```

`attach()` takes `addr=` to skip the scan, or `variables=` (a
`arvern_debug.symbols.VariableTable`) to resolve `_SEGGER_RTT` from an
ELF instead. Reads go over SBA, so they work on a running hart. Note `read()` is
**destructive** -- it advances the target's read pointer -- so only one consumer
per target.

## Layout

See [../concepts.md](../concepts.md#the-software-layers-for-the-curious)
for the layer table. Adding a new transport is one new `Transport` subclass in
`arvern_debug.transport`; nothing above it changes. Docstrings on each module and
public method are the authoritative API reference.
