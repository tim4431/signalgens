# signalgens

Drivers for the lab's function / arbitrary waveform generators, served on
[insthub](../insthub/README.md): one background program holds each generator,
and any Python program on this computer uses it through that program
(experiment scripts, notebooks, insthub's window and AI agents, all at the same
time). The same words drive every make: `configure(1, shape="sine",
frequency=1e3, amplitude=0.5)` works on an SDG2042X, an SDG1022X Plus, a
Keysight 33522B or a simulator.

```
 your scripts / notebooks ──insthub──▶ signalgens server ──VISA──▶ Siglent SDG2042X  (raw socket 5025)
 insthub gui / AI agents                (one connection,          SDG1022X Plus, ... Keysight, Rigol, Tektronix
                                         one thread each)
```

> **Status, 2026-11-26.** The Siglent driver runs on the lab's SDG2042X
> (firmware 2.01.01.38R4, 10.108.57.32): every shape, the clamp report, the load
> rescale, the limits, a 1000-point arbitrary waveform, TrueArb, AM and burst,
> measured on the Rigol scope's CH2 (`scripts/check_generator.py --exercise 2
> --scope rigol:2`). Only CH2 was ever changed; CH1 was only read. The other
> SDG series (the SDG1022X Plus among them), Keysight, Rigol and Tektronix are
> written from their programming guides and tested against emulators only:
> run the check script on one before trusting it. No GUI yet: insthub's window
> shows every generator on its ready-made device page.

## Setup

```bash
cd ~/Code/signalgens
./setup.sh             # .venv (Python 3.12) with pyvisa, numpy, insthub, this package
```

`setup.sh` takes insthub from `../insthub`, editable, when that checkout is
there, else the newest commit of its repository's `main` (run it again to
update). By hand, `uv venv .venv && uv pip install -p .venv/bin/python -r requirements.txt`
always takes the repository's `main`.

## Run it

```bash
.venv/bin/insthub serve instruments.toml                                 # foreground; Ctrl-C to stop
.venv/bin/insthub service install instruments.toml --name signalgens     # or in the background, at every login
```

`instruments.toml` lists the generators and their VISA addresses (the
SDG2042X at `TCPIP0::10.108.57.32::5025::SOCKET`; the SDG1022X Plus is a
commented template until it has an address). Add `limits` there for a channel
wired to something delicate (below).

## Use it

**Python**, from any environment that has insthub:

```python
import insthub
sdg = insthub.device("sdg2042x")

sdg.settings()                         # {"model", "channels": {"1": {...}, "2": {...}}, "system": {...}}
sdg.configure(2, shape="square", frequency=10e3, high=3.3, low=0)       # returns channel 2, read back
sdg.configure(2, shape="sine", frequency=1e6, amplitude=0.5, offset=0, load=50)
sdg.output(2, True)                    # on (only if its levels are within its limits); sdg.output(2) reads it
sdg.outputs_off()                      # every output off

import numpy as np                     # an arbitrary waveform: one period, in volts
t = np.linspace(0, 1, 1000, endpoint=False)
sdg.load_arb(2, 0.4 * np.sin(2 * np.pi * t) ** 3 + 0.1, frequency=1e3)   # or sample_rate=1e6 (TrueArb)

snap = sdg.settings()                  # keep next to your data ...
sdg.restore(snap)                      # ... and put it back later

# Siglent's own commands, by Siglent's names (read back after each):
sdg.set_burst(2, True, GATE_NCYC="NCYC", TIME=3, TRSR="MAN"); sdg.trigger(2)
sdg.set_modulation(1, True, "AM", FRQ=100, DEPTH=50)
sdg.set_sweep(1, True, START=1e3, STOP=1e5, TIME=0.5)
sdg.list_waveforms()                   # built-in arbs; configure(1, shape="arb", arb="Sinc")
```

`examples/basic.py` is a runnable version (on the simulator with `--sim`).

**Shell:**

```bash
.venv/bin/insthub info sdg2042x
.venv/bin/insthub call sdg2042x settings
.venv/bin/insthub call sdg2042x configure 2 shape=sine frequency=1000 amplitude=1
.venv/bin/insthub call sdg2042x output 2 false
.venv/bin/insthub release sdg2042x     # let EasyWaveX connect; the next call reconnects
```

## The same words on every generator

[signalgens/common.py](signalgens/common.py) defines them; every driver is a
`Generator` ([signalgens/generator.py](signalgens/generator.py)) and gets these
commands:

| Command | Does |
|---|---|
| `settings(channel=None)` | everything, read now, in SI units: per channel `output`, `shape`, `frequency` (Hz), `amplitude` (Vpp), `offset`, `high`, `low` (V), `phase` (deg), `duty`, `symmetry` (%), `width`, `rise`, `fall`, `delay` (s), `stdev`, `mean` (V, noise), `arb`, `sample_rate`, `load` (ohms or `"highz"`), `polarity`, `mode` (`continuous`, `am`, `fm`, ..., `sweep`, `burst`); a channel has only the keys its shape takes |
| `configure(channel, **settings)` | any of those; amplitude+offset or high+low; `period`; `shape="triangle"`. Returns the channel read back: instruments round and clamp without an error, and what differs is logged and shown on the device's state (`note`) |
| `output(channel, on=None)`, `outputs_off()` | switch / read the outputs |
| `restore(settings)` | put back a `settings()` snapshot (outputs off first, on last) |
| `load_arb(channel, samples, frequency= \| sample_rate=, volts=True)` | upload one period and play it; with `volts=True` the samples are the output voltages |
| `check_limits()`, `get_limits()` | see Limits |

What `configure` takes care of, the same on every make: the load is sent
first (it rescales the displayed levels), levels in an order that never leaves
the instrument's range in between, an output asked off goes off first and one
asked on goes on last. A changed shape that ends a burst or a modulation says so.

## Limits

```toml
[devices.sdg2042x]
...
limits = { ch1 = { vmax = 1.0, vmin = 0.0 }, all = { max_amplitude = 5.0 } }   # vmax, vmin (V), max_amplitude (Vpp), max_frequency (Hz)
```

A change that would take a channel outside its window is refused before
anything is sent (`LimitError`). The check predicts what the instrument will do:
the load rescale, and AM peaks (offset ± (1 + depth) · amplitude/2, measured on
the SDG2042X). A channel found outside its window with its output on (changed
on the front panel, or by a read-back) is switched off: by `configure`,
`output`, `check_limits()` and the server's refresh every 2 s. Limits come only
from the server file: nothing on the bus changes them. Raw SCPI bypasses them,
which is why `scpi_write`, `scpi_query` and `scpi_query_block` are marked
dangerous (AI agents need `call_dangerous`, the window asks first). To make
switching an output on dangerous too: `dangerous = ["output"]` in the device's table.

The levels are what the generator displays **for its load setting**. Into a
high-Z input, a generator set to 50 Ω puts out twice what it shows.

## Instruments

| `model =` | Instruments | Status |
|---|---|---|
| `siglent_sdg` | Siglent SDG800, SDG1000, SDG1000X, **SDG1000X Plus** (SDG1022X/1032X/1062X Plus), **SDG2000X** (SDG2042X/2082X/2122X), SDG3000X, SDG6000X/X-E, SDG7000A: one driver, the series from `*IDN?` | SDG2042X run on hardware; the others from Siglent's guides ([docs/siglent-sdg.md](docs/siglent-sdg.md)) |
| `keysight_33500` | Keysight / Agilent 33500B, 33600A | from the manual; emulator |
| `signalgens.drivers.scpi_generic:Keysight33200` | 33210A, 33220A, 33250A | from the manual |
| `rigol_dg` | Rigol DG800, DG900, DG1000Z, DG2000, DG4000 | from the manuals |
| `tektronix_afg` | Tektronix AFG1000, AFG3000, AFG31000 | from the manuals |
| `simulated` (+ `sim_model = "SDG2042X"`), `simulated_keysight` | the real Siglent / Keysight driver on an emulated instrument | no hardware needed |

[docs/drivers.md](docs/drivers.md) says what each standard-SCPI driver does and
does not do yet, and how to add a make.

## The Siglent SDG, in short

What the SDG2042X does that its guide does not say, all handled by the driver
(details and evidence in [docs/siglent-sdg.md](docs/siglent-sdg.md)):

* **It drops a setting that arrives while it is still carrying out the one
  before**, without an error. Every setting the driver sends is followed by `*OPC?`.
* Values out of range are clamped, unknown parameters and shapes it lacks
  (PRBS, IQ) are ignored: all without an error. So everything is read back, and
  the shape is checked against the series before sending.
* A query it does not know gets no reply at all (a timeout): the driver sends
  only what each series has.
* Any shape change ends a burst, a sweep or a modulation.
* Modulation, sweep and burst parameters are dropped while their state is off.
* Use the raw socket (`::5025::SOCKET`), not VXI-11: pyvisa-py splits an upload
  over VXI-11 so that the SDG takes the next command for wave data.
* Large uploads (170-210 kB, about three per power cycle) have hung the LAN of
  SDGs on this firmware (reported, not seen here): the driver waits after an
  upload in proportion to its size.

## Testing

```bash
.venv/bin/python -m pytest tests      # 74 tests, about 2 s; no instrument or network needed
```

They run the real drivers against emulators that reply as the SDG2042X did
(signalgens/sim/sdg.py) and as Keysight's guide documents, Rigol's and
Tektronix's command strings against their manuals, the bus device in-process,
and `instruments.toml` and `insthub-extension.toml` against the code.
`.venv/bin/insthub check . --import` checks the manifest.

## Checking the hardware

```bash
.venv/bin/python scripts/check_generator.py TCPIP0::10.108.57.32::5025::SOCKET        # read only
.venv/bin/python scripts/check_generator.py TCPIP0::... --exercise 2 --scope rigol:2   # works CH2 only, then puts it back
```

Stop the server first (or `insthub release sdg2042x`): two connections would
interleave their commands. `--model keysight_33500` (etc.) for another make.

## Layout

```
signalgens/
  base.py          Instrument: one VISA connection, @expose, reconnect on link errors (from the oscilloscopes project)
  common.py        the shared words: shapes, settings, units, limits, the load rescale, AM peaks
  generator.py     Generator: settings / configure / output / restore / load_arb, once for every make
  drivers/         siglent_sdg.py (every SDG series), scpi_generic.py (Keysight, Rigol, Tektronix), the registry
  sim/             emulated SDG and Keysight, and the emulated VISA link
  bus.py           SignalGenerator: a driver as an insthub device; state, refresh, the guards
instruments.toml        the server: which generators, at which addresses, their limits
insthub-extension.toml  what this folder offers insthub (insthub ext add .)
docs/siglent-sdg.md     the SDG: what was measured, series differences, specs
docs/drivers.md         the other makes; adding one
examples/basic.py       using a generator from a script
scripts/check_generator.py
tests/                  pytest, no hardware
```
