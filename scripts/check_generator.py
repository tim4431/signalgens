"""Check a generator with the drivers here, directly over VISA (stop its insthub server first, or
use another address: two connections to one instrument interleave their commands).

    .venv/bin/python scripts/check_generator.py TCPIP0::10.108.57.32::5025::SOCKET
        read only: identity, series, every channel's settings, the error queue, timings
    .venv/bin/python scripts/check_generator.py TCPIP0::... --exercise 2 [--scope rigol:2]
        also works channel 2 (ONLY that channel) through every shape, a clamp, the load rescale,
        the limits, a small arbitrary waveform (2 kB), TrueArb, AM and a burst, then puts the
        channel back as it was (burst, modulation and sweep included).  --scope DEVICE:CH also
        measures the output on an oscilloscope served on insthub (the oscilloscopes project) and
        puts the scope's settings back.  Its output keeps whatever on/off state it had.

    --model keysight_33500 | rigol_dg | tektronix_afg   another make's driver (default siglent_sdg)
"""
from __future__ import annotations

import argparse
import sys
import time
import traceback
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from signalgens import common  # noqa: E402
from signalgens.common import LimitError  # noqa: E402
from signalgens.drivers import load_driver  # noqa: E402

FAILS: list[str] = []


def step(name: str):
    def wrap(fn):
        def run(*a, **kw):
            t = time.perf_counter()
            try:
                note = fn(*a, **kw)
                print(f"  ok    {name:44} {1e3 * (time.perf_counter() - t):7.0f} ms  {note or ''}")
            except Exception as e:
                FAILS.append(name)
                print(f"  FAIL  {name:44} {type(e).__name__}: {e}")
                traceback.print_exc(limit=2, file=sys.stdout)
        return run
    return wrap


def close(a, b, rel=2e-3):
    return abs(a - b) <= rel * max(abs(a), abs(b), 1e-6)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("resource")
    ap.add_argument("--model", default="siglent_sdg")
    ap.add_argument("--exercise", type=int, metavar="CHANNEL", help="work this channel (only it), then put it back")
    ap.add_argument("--scope", metavar="DEVICE:CH", help="measure the output on an insthub scope channel")
    args = ap.parse_args()

    g = load_driver(args.model)("check", args.resource)
    t = time.perf_counter()
    g.connect()
    print(f"{g.idn_string}  (connected in {1e3 * (time.perf_counter() - t):.0f} ms)")
    if hasattr(g, "series_info"):
        print("series:", g.series_info())
    t = time.perf_counter()
    s = g.settings()
    print(f"settings ({1e3 * (time.perf_counter() - t):.0f} ms):")
    for c, ch in s["channels"].items():
        print(f"  ch{c}: {common.summary(ch)}\n        {ch}")
    print("  system:", s.get("system"))
    print("errors:", g.get_errors())
    if args.exercise:
        exercise(g, args.exercise, args.scope)
    g.disconnect()
    print("FAILED: " + ", ".join(FAILS) if FAILS else "all passed")
    return 1 if FAILS else 0


# ------------------------------------------------------------------------------------------- exercise
def exercise(g, c: int, scope_spec: str | None) -> None:
    scope = Scope(scope_spec) if scope_spec else None
    snap = g.settings(c)["channels"][str(c)]
    raw = {}
    if hasattr(g, "get_burst"):
        raw = {"burst": g.get_burst(c), "modulation": g.get_modulation(c),
               "sweep": g.get_sweep(c) if g.series.sweep else {"STATE": "OFF"}}
    print(f"\nexercising channel {c} (was: {common.summary(snap)}; {[k for k, v in raw.items() if v['STATE'] == 'ON']})")
    try:
        run_steps(g, c, scope)
    finally:
        print(f"putting channel {c} back")
        put_back(g, c, snap, raw)
        if scope:
            scope.put_back()


def run_steps(g, c, scope) -> None:
    if hasattr(g, "set_burst"):
        @step("modes off (burst, modulation, sweep)")
        def _():
            g.set_burst(c, False)
            g.set_modulation(c, False)
            if g.series.sweep:
                g.set_sweep(c, False)
            assert g.settings(c)["channels"][str(c)]["mode"] == "continuous"
        _()

    shapes = [("sine", {"frequency": 1e3, "amplitude": 1.0, "offset": 0.0, "phase": 30.0}),
              ("square", {"frequency": 2e3, "high": 1.0, "low": 0.0, "duty": 30.0}),
              ("ramp", {"frequency": 500.0, "amplitude": 0.8, "offset": 0.1, "symmetry": 20.0}),
              ("pulse", {"frequency": 1e3, "high": 0.5, "low": -0.5, "width": 1e-4}),
              ("noise", {"stdev": 0.1, "mean": 0.0} if "stdev" in g.shape_keys["noise"] else
               {"amplitude": 0.5, "offset": 0.0}),
              ("dc", {"offset": 0.25})]
    for shape, kw in shapes:
        @step(f"configure {shape}")
        def _(shape=shape, kw=kw):
            got = g.configure(c, shape=shape, **kw)
            bad = [f"{k}={got.get(k)}" for k, v in kw.items() if not close(got.get(k, float('nan')), v)]
            assert got["shape"] == shape and not bad, f"read back {bad}: {got}"
            return common.summary(got)
        _()

    @step("a frequency out of range is clamped and reported")
    def _():
        g.configure(c, shape="sine", amplitude=1.0, offset=0.0)
        got = g.configure(c, frequency=1e10)
        assert got["frequency"] < 1e10 and g.last_differences, got
        g.configure(c, frequency=1e3)
        return g.last_differences and f"{got['frequency']:g} Hz"
    _()

    @step("the load setting rescales the displayed levels")
    def _():
        g.configure(c, amplitude=1.0, offset=0.5, load="highz")
        got = g.configure(c, load=50)
        assert close(got["amplitude"], 0.5) and close(got["offset"], 0.25), got
        got = g.configure(c, load="highz")
        assert close(got["amplitude"], 1.0), got
        g.configure(c, offset=0.0)
    _()

    @step("limits refuse before sending, and guard the output")
    def _():
        old = g.limits.get(c, {})
        g.limits[c] = {"vmax": 0.6, "vmin": -0.6}
        try:
            before = g.settings(c)["channels"][str(c)]
            try:
                g.configure(c, amplitude=2.0)
                raise AssertionError("not refused")
            except LimitError:
                pass
            assert g.settings(c)["channels"][str(c)] == before
        finally:
            g.limits[c] = old
    _()

    if hasattr(g, "read_waveform") and g.series.upload:
        volts = 0.4 * np.sin(np.linspace(0, 2 * np.pi, 1000, endpoint=False)) ** 3 + 0.1

        @step("load_arb 1000 points (2 kB), read back")
        def _():
            got = g.load_arb(c, volts, frequency=1e3, name="insthub")
            assert got["shape"] == "arb" and got["arb"] == "insthub", got
            assert close(got["amplitude"], 0.8, 1e-3) and close(got["offset"], 0.1, 1e-2), got
            back = g.read_waveform("insthub")
            assert back.size == 1000 and back.min() == -32768 and back.max() == 32767, (back.min(), back.max())
            if scope:
                m = scope.measure(1e3, 0.1, 0.8)
                assert close(m["VMAX"], 0.5, 0.05) and close(m["VMIN"], -0.3, 0.07), m
                return f"scope: {m}"
        _()

        if g.series.true_arb:
            @step("TrueArb at 1 MSa/s, back to DDS")
            def _():
                got = g.load_arb(c, volts, sample_rate=1e6, name="insthub")
                assert got.get("sample_rate") == 1e6 and close(got["frequency"], 1e3) and got["arb"] == "insthub", got
                got = g.set_sample_rate(c, None)
                assert got == {"MODE": "DDS"}, got
            _()

    if hasattr(g, "set_modulation"):
        @step("AM at 50 %, read as mode am with its depth")
        def _():
            g.configure(c, shape="sine", frequency=1e3, amplitude=1.0, offset=0.0)
            m = g.set_modulation(c, True, "AM", SRC="INT", FRQ=100, DEPTH=50)
            ch = g.settings(c)["channels"][str(c)]
            assert m["AM"]["DEPTH"] == 50 and ch["mode"] == "am" and ch["am_depth"] == 50, (m, ch)
            if scope:
                meas = scope.measure(100, 0.0, 1.5)
                assert close(meas["VMAX"], 0.75, 0.06), meas            # (1 + 0.5) * 1 Vpp / 2
                return f"scope: {meas}"
            g.set_modulation(c, False)
        _()

        @step("burst of 3 cycles, manual trigger")
        def _():
            g.set_modulation(c, False)
            b = g.set_burst(c, True, GATE_NCYC="NCYC", TRSR="MAN", TIME=3)
            assert b["TIME"] == 3 and b["TRSR"] == "MAN", b
            g.trigger(c)
            assert g.settings(c)["channels"][str(c)]["mode"] == "burst"
            g.set_burst(c, True, TRSR="INT")
            g.set_burst(c, False)
        _()


def put_back(g, c, snap, raw) -> None:
    @step(f"channel {c} as it was")
    def _():
        if raw:
            g.set_burst(c, False)
            g.set_modulation(c, False)
            if g.series.sweep:
                g.set_sweep(c, False)
        rest = common.restorable(snap)
        out = rest.pop("output", None)
        g.configure(c, **rest)
        if raw.get("modulation", {}).get("STATE") == "ON":
            kind = raw["modulation"]["type"]
            g.set_modulation(c, True, kind, **raw["modulation"][kind])
        if raw.get("sweep", {}).get("STATE") == "ON":
            g.set_sweep(c, True, **{k: v for k, v in raw["sweep"].items() if k not in ("STATE", "CARR")})
        if raw.get("burst", {}).get("STATE") == "ON":
            b = raw["burst"]
            order = ["GATE_NCYC", "TRSR"] + [k for k in b if k not in ("STATE", "CARR", "GATE_NCYC", "TRSR",
                                                                         "COUNTER")]
            g.set_burst(c, True, **{k: b[k] for k in order if k in b})
        if out is not None:
            g.output(c, out)
        now = g.settings(c)["channels"][str(c)]
        assert common.restorable(now) == common.restorable(snap), (now, snap)
        if raw.get("burst", {}).get("STATE") == "ON":
            b = g.get_burst(c)
            assert {k: v for k, v in b.items() if k != "CARR"} == {k: v for k, v in raw["burst"].items()
                                                                  if k != "CARR"}, b
        return common.summary(now)
    _()


class Scope:
    """A channel of an oscilloscope served on insthub, set up for one measurement at a time."""

    def __init__(self, spec: str):
        import insthub

        name, ch = spec.rsplit(":", 1)
        self.dev, self.ch = insthub.device(name), int(ch)
        s = self.dev.settings()
        ch_s = s["channels"][str(self.ch)]
        self.saved = {"timebase_scale": s["timebase"]["scale"], "timebase_position": s["timebase"]["position"],
                      "trigger_source": s["trigger"]["source"], "trigger_level": s["trigger"]["level"],
                      f"ch{self.ch}_scale": ch_s["scale"], f"ch{self.ch}_offset": ch_s["offset"]}

    def measure(self, freq: float, center: float, span: float) -> dict:
        self.dev.configure(**{"timebase_scale": common_125(2 / freq / 10), "timebase_position": 0,
                              "trigger_source": f"CH{self.ch}", "trigger_level": center,
                              f"ch{self.ch}_scale": common_125(span / 5), f"ch{self.ch}_offset": -center})
        time.sleep(1.0)
        return self.dev.measure_many(["VMAX", "VMIN", "VPP"], self.ch)

    def put_back(self) -> None:
        self.dev.configure(**self.saved)


def common_125(x: float) -> float:
    import math
    e = math.floor(math.log10(x))
    return min((m * 10.0 ** k for k in (e, e + 1) for m in (1, 2, 5) if m * 10.0 ** k >= x))


if __name__ == "__main__":
    sys.exit(main())
