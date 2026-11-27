"""Example: use a signal generator from any Python program, through insthub.

    .venv/bin/insthub serve instruments.toml      # in another terminal, or as a background service
    .venv/bin/python examples/basic.py            # the SDG2042X (channel 2, cabled to the Rigol's CH2)
    .venv/bin/python examples/basic.py --sim      # a simulated SDG2042X in this process, no hardware

It changes channel 2 and puts it back at the end, its burst included.
"""
import sys

import insthub
import numpy as np

if "--sim" in sys.argv:
    from signalgens.bus import SignalGenerator

    srv = insthub.Server("sim", [SignalGenerator("sdg-sim", "simulated", sim_model="SDG2042X")], ipc=False).start()
    sdg = srv.device("sdg-sim")
else:
    sdg = insthub.device("sdg2042x")              # found by name; no address or port

before = sdg.settings()                           # everything, read now, in SI units
burst = sdg.get_burst(2)                          # Siglent's burst settings, to put back too
print(sdg.state()["ch1"], "|", sdg.state()["ch2"])

try:
    ch = sdg.configure(2, shape="sine", frequency=10e3, amplitude=1.0, offset=0.0)
    print("set:", ch)                             # read back: the generator rounds and clamps silently
    print("note:", sdg.state().get("note"))      # what it changed, if anything

    t = np.linspace(0, 1, 1000, endpoint=False)    # one period of an arbitrary waveform, in volts
    ch = sdg.load_arb(2, 0.4 * np.sin(2 * np.pi * t) ** 3 + 0.1, frequency=1e3)
    print("arb:", ch["arb"], ch["amplitude"], "Vpp")

    print("burst:", sdg.set_burst(2, True, GATE_NCYC="NCYC", TIME=3, PRD=0.01))   # Siglent's own words
finally:
    sdg.set_burst(2, False)
    sdg.restore({"channels": {"2": before["channels"]["2"]}})   # channel 2's wave, load and output as they were
    if burst["STATE"] == "ON":                                   # ... and its burst (a shape change ends one)
        keys = ["GATE_NCYC", "TRSR"] + [k for k in burst if k not in ("STATE", "CARR", "GATE_NCYC", "TRSR", "COUNTER")]
        sdg.set_burst(2, True, **{k: burst[k] for k in keys if k in burst})
    print("back:", sdg.state()["ch2"])
