<p align="center">
  <img src="../images/aRVern_light.png" alt="aRVern" width="180">
</p>

# `arvern_debug` — the Python library

Every tool is a front end of `arvern_debug`. Use the library directly to script the
core, run automated tests or build another front end. It keeps the link open between
calls, which is much faster than calling `arvern-cli` in a loop.

## Opening a link

`Target` is the top-level object. Open one for the transport in use:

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

Or name the transport in an argument, as the tools do:

```python
t = Target.open_link("i2c", port="/dev/cu.usbmodemXXXX", i2c_speed="400k")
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
t.resume()                    # no-op if the hart is already running
t.reset()                     # ndmreset, then run (never halts, even after reset_halt)
t.info()                      # {'dm_version', 'dmstatus', 'halted', ...}
t.close()
```

## Loading firmware

```python
t.load_elf("fw.elf", verify=True)     # segments at their load addresses
t.reset()                             # run it
```

## Debug Module access

`t.dm` is the `DebugModule`, the layer below `Target`: abstract commands, SBA,
triggers, `dtmcs`/`dmstatus`, single-step primitives.

```python
t.dm.dmstatus()
t.dm.sba_write32(0x80000000, 0xdeadbeef)
t.dm.sba_read32(0x80000000)
```

## Testing without hardware

`arvern_debug.mock` is a pure-Python model of the DTM that answers the wire
protocol. `Target.open_mock()` returns the whole stack in-process: the same `Target`
object, with no serial port. The test suite also runs the real `UartTransport` over
a PTY against this mock, which covers the byte framing.

```python
t = Target.open_mock()
t.halt()
assert t.is_halted()
```

The mock answers at once by default. To model a slower target, create the
`MockDm` and pass it: `resume_latency=N` delays a resume (and a
single-step) by N `dmstatus` reads, `sb_busy_ops=N` keeps each bus access busy
for N link transactions (an access issued meanwhile is dropped and flagged, as
on the real Debug Module), and `sb_error_addrs={...}` makes chosen addresses
fail with a bus error. `misa=None`, `rv32e=True` and `tinfo=False` model,
respectively, a core without a readable `misa`, with an RV32E register file, and
without a `tinfo` CSR.

```python
from arvern_debug.mock import MockDm
t = Target.open_mock(MockDm(sb_busy_ops=3, resume_latency=2))
```

## SEGGER RTT

`arvern_debug.rtt` is the host side of the RTT protocol. It does not depend on Qt
and works with any object that has `read_word`, `write_word`, `read_mem` and
`write_mem`, such as a `Target` or a test stub:

```python
from arvern_debug.rtt import RttSession

rtt = RttSession.attach(target)          # scans SRAM for the "SEGGER RTT" block
print(rtt.summary())                     # geometry: buffers, sizes, mode
rtt.write(b"3\n")                        # host -> target, down-channel 0
while True:
    data = rtt.read()                    # drain up-channel 0 (advances RdOff)
    if data:
        print(data.decode("utf-8", "replace"), end="")
```

`attach()` takes `addr=` to skip the scan, or `variables=` (an
`arvern_debug.symbols.VariableTable`) to resolve `_SEGGER_RTT` from an
ELF instead. Reads use SBA, so they work on a running hart. `read()`
**removes the data it returns** (it advances the target's read pointer), so use one
reader per target.

## Package layout

See [../concepts.md](../concepts.md#software-layers)
for the layer table. A new transport is one `Transport` subclass in
`arvern_debug.transport`; nothing above it changes. The docstrings of the modules and
public methods are the API reference.
