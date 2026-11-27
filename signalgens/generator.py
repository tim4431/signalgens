"""Generator: the common interface (signalgens.common), written once for every make.

A driver subclasses Generator and implements a few primitives in the common words:

    _read_channel(c) -> dict          one channel's settings, read now (common.SHAPE_KEYS)
    _apply(c, changes, current)       send the changes (never `output`), keys in the order given
    _write_output(c, on)              switch one output
    _read_system() -> dict            optional: {"reference": "internal"}, ...
    _upload_arb(c, codes_norm, name)  optional: an arbitrary waveform in [-1, 1], played on c
    _set_arb_rate(c, sample_rate)     optional: play the arb point by point (TrueArb, SRAT)

and Generator turns them into the exposed commands: settings, configure, output, outputs_off,
restore, load_arb, get_limits.  What it does around the primitives, the same for every make:

  * configure() normalizes the request (common.clean_request), works out what the channel will
    be (common.prospective) and checks that against the channel's limits BEFORE sending anything;
  * an output asked off goes off first; one asked on goes on last, after the other changes;
  * the levels are sent in an order that never leaves the instrument's range in between
    (common.level_order), load before levels (it changes what the levels mean);
  * it reads the channel back and returns that: the instrument rounds and clamps silently.
    What differs from the request is logged (and shown on the bus state).  A read-back outside
    the limits switches the output off and raises LimitError.
"""
from __future__ import annotations

import logging

import numpy as np

from . import common
from .base import Instrument, InstrumentError, expose
from .common import LimitError

log = logging.getLogger("signalgens")

#: The order in which configure() hands the changes to _apply.
APPLY_ORDER = ("load", "shape", "arb", "frequency", "LEVELS", "phase", "duty", "symmetry", "width", "rise", "fall",
               "delay", "polarity")


class Generator(Instrument):
    """A function / arbitrary waveform generator in the common vocabulary (signalgens.common)."""

    driver_name = "generator"
    #: Channels of this model (a driver may set it from *IDN? in on_connect).
    n_channels = 2
    #: The keys each shape takes on this make.
    shape_keys = common.SHAPE_KEYS
    #: The shapes this model has (a driver narrows it once *IDN? says which model).  An SDG
    #: ignores a shape it lacks without an error, so configure() refuses it before sending.
    shapes: tuple = common.SHAPES
    #: What the model can do, for the bus metadata and the docs: {"max_frequency": {"sine": 40e6}, ...}.
    spec: dict = {}
    #: Points of an uploaded arbitrary waveform: (min, max); DAC codes as (min code, max code).
    arb_points = (2, 16384)
    arb_codes = (-32768, 32767)

    def __init__(self, name: str, resource: str, limits: dict | None = None, **options):
        super().__init__(name, resource, **options)
        self.limits = common.parse_limits(limits, 8)
        self.last_differences: list[str] = []

    # ------------------------------------------------------------ primitives (lock held, connected)
    def _read_channel(self, c: int) -> dict:
        raise NotImplementedError

    def _apply(self, c: int, changes: dict, current: dict) -> None:
        raise NotImplementedError

    def _write_output(self, c: int, on: bool) -> None:
        raise NotImplementedError

    def _read_system(self) -> dict:
        return {}

    def _upload_arb(self, c: int, norm: np.ndarray, name: str) -> None:
        raise InstrumentError(f"{self.driver_name}: uploading arbitrary waveforms is not written yet")

    def _set_arb_rate(self, c: int, sample_rate: float | None) -> bool:
        """Play the arb point by point at sample_rate (None: back to frequency mode).  Returns
        False if the instrument cannot, so that load_arb falls back to frequency = rate / points."""
        return False

    def _errors(self) -> list[str]:
        """The instrument's error queue, read and cleared (a driver that has one says what is in
        it).  Read after every change: configure and load_arb raise what it holds, AFTER the
        read-back has been checked against the limits."""
        return []

    def _raise_errors(self, c: int, errors: list[str], got: dict) -> None:
        if errors:
            raise InstrumentError(f"channel {c}: the instrument reported {'; '.join(errors)}; "
                                  f"it is now: {common.summary(got)}")

    # ------------------------------------------------------------ helpers
    def _ch(self, channel) -> int:
        try:
            c = int(str(channel).upper().removeprefix("CH").removeprefix("C"))
        except ValueError:
            raise ValueError(f"channel must be 1..{self.n_channels}, got {channel!r}") from None
        if not 1 <= c <= self.n_channels:
            raise ValueError(f"channel must be 1..{self.n_channels}, got {channel!r}")
        return c

    def _limits_for(self, c: int) -> dict:
        return self.limits.get(c, {})

    def _check(self, c: int, target: dict, what: str) -> None:
        probs = common.limit_problems(target, self._limits_for(c))
        if probs:
            raise LimitError(f"channel {c}: {what} refused, nothing was sent: {'; '.join(probs)} "
                             f"(limits from the server file: {self._limits_for(c)})")

    def _guard(self, c: int, ch: dict, found: str) -> list[str]:
        """The one rule for a channel found outside its limits: with its output on, the output is
        switched off and LimitError raised; with it off, what is wrong is returned."""
        probs = common.limit_problems(ch, self._limits_for(c))
        if probs and ch.get("output"):
            self._write_output(c, False)
            raise LimitError(f"channel {c}: {found} {'; '.join(probs)}; output switched off")
        return probs

    def _check_readback(self, c: int, got: dict) -> None:
        """After a change: a channel outside its limits is switched off (and LimitError raised)."""
        if self._guard(c, got, "the instrument now puts out"):
            raise LimitError(f"channel {c}: the instrument now puts out "
                             f"{'; '.join(common.limit_problems(got, self._limits_for(c)))} (output off)")

    @staticmethod
    def _ordered(changes: dict, current: dict) -> dict:
        out = {}
        for key in APPLY_ORDER:
            if key == "LEVELS":
                for k in common.level_order(current, changes):
                    out[k] = changes[k]
            elif key in changes:
                out[key] = changes[key]
        return out

    # ------------------------------------------------------------ the common interface
    @expose
    def settings(self, channel: int | None = None) -> dict:
        """All settings in the common vocabulary (signalgens.common), read now: every channel and
        the system part, or with `channel` only that channel ({"channels": {"1": {...}}})."""
        if channel is not None:
            c = self._ch(channel)
            return {"channels": {str(c): self._read_channel(c)}}
        out = {"model": self.identify()["model"],
               "channels": {str(c): self._read_channel(c) for c in range(1, self.n_channels + 1)}}
        system = self._read_system()
        if system:
            out["system"] = system
        return out

    @expose
    def configure(self, channel: int = 1, *, shape: str | None = None, frequency: float | None = None,
                  period: float | None = None, amplitude: float | None = None, offset: float | None = None,
                  high: float | None = None, low: float | None = None, phase: float | None = None,
                  duty: float | None = None, symmetry: float | None = None, width: float | None = None,
                  rise: float | None = None, fall: float | None = None, delay: float | None = None,
                  stdev: float | None = None, mean: float | None = None, load: float | str | None = None,
                  polarity: str | None = None, arb: str | None = None, output: bool | None = None) -> dict:
        """Change any setting of one channel, in SI units: shape (sine, square, ramp, triangle, pulse,
        noise, dc, arb, prbs), frequency (Hz) or period (s), amplitude (Vpp) and offset (V) or high
        and low (V), phase (deg), duty (%, square and pulse), symmetry (%, ramp), width, rise, fall,
        delay (s, pulse), stdev and mean (V, noise), load (ohms or 'highz'), polarity (normal /
        inverted), arb (name of a stored arbitrary waveform), output (on/off: off goes first, on
        last).  Checked against the channel's limits before anything is sent.  Returns the
        channel's settings read back: the instrument rounds and clamps without an error."""
        c = self._ch(channel)
        asked_raw = dict(shape=shape, frequency=frequency, period=period, amplitude=amplitude, offset=offset,
                         high=high, low=low, phase=phase, duty=duty, symmetry=symmetry, width=width, rise=rise,
                         fall=fall, delay=delay, stdev=stdev, mean=mean, load=load, polarity=polarity, arb=arb,
                         output=output)
        cur = self._read_channel(c)
        self._guard(c, cur, "was found (changed on the instrument?) at")
        asked = common.clean_request(asked_raw, self.shape_keys, cur.get("shape"))
        if asked.get("shape") is not None and asked["shape"] == cur.get("shape"):
            del asked["shape"]                      # not resent: on an SDG any shape command ends a burst
        if "shape" in asked and asked["shape"] not in self.shapes:
            raise ValueError(f"this {self.identify()['model'] or self.driver_name} has no {asked['shape']} shape; "
                             f"it has {', '.join(self.shapes)}")
        target = common.prospective(cur, asked)
        self._check(c, target, "this change")
        stale = self._errors()                      # so that what is read after the change is its own
        if stale:
            log.info("%s: error queue held %s before this change", self.name, stale)
        if asked.get("output") is False and cur.get("output"):
            self._write_output(c, False)
        changes = {k: v for k, v in asked.items() if k != "output"}
        if changes:
            self._apply(c, self._ordered(changes, cur), cur)
        if asked.get("output") is True and not cur.get("output"):
            self._write_output(c, True)
        errors = self._errors()
        got = self._read_channel(c)
        self._check_readback(c, got)
        self._raise_errors(c, errors, got)
        self.last_differences = common.differences(asked, got)
        if cur.get("mode") != got.get("mode"):
            self.last_differences.append(f"mode: was {cur.get('mode')}, now {got.get('mode')}")
        if self.last_differences:
            log.warning("%s: channel %d: %s", self.name, c, "; ".join(self.last_differences))
        return got

    @expose
    def output(self, channel: int = 1, on: bool | None = None) -> bool:
        """Switch a channel's output on or off (on: only if its present levels are within its
        limits); without `on`, say whether it is on.  Returns the state read back."""
        c = self._ch(channel)
        if on is not None:
            on = common.norm_bool(on)
            if on:
                cur = self._read_channel(c)
                self._check(c, cur, "switching the output on")
            self._write_output(c, on)
        return bool(self._read_channel(c).get("output"))

    @expose
    def outputs_off(self) -> list[bool]:
        """Every output off, at once, whatever else is going on.  Returns each channel's state."""
        for c in range(1, self.n_channels + 1):
            self._write_output(c, False)
        return [bool(self._read_channel(c).get("output")) for c in range(1, self.n_channels + 1)]

    @expose
    def restore(self, settings: dict) -> dict:
        """Put back what settings() returned (all channels, or the ones given): outputs that are to
        be off go off first, then every channel's settings, then the outputs that are to be on.
        Each channel is checked against its limits.  Returns the settings read back."""
        channels = settings.get("channels", settings)
        wanted = {self._ch(c): common.restorable(ch) for c, ch in channels.items()}
        for c, ch in wanted.items():
            if ch.get("output") is False:
                self._write_output(c, False)
        for c, ch in wanted.items():
            rest = {k: v for k, v in ch.items() if k != "output"}
            if rest:
                self.configure(c, **rest)
        for c, ch in wanted.items():
            if ch.get("output"):
                self.output(c, True)
        return self.settings()

    @expose
    def check_limits(self, channel: int | None = None) -> dict:
        """Read the channels (or one) and switch off every output found outside its limits (a
        change made on the front panel).  Returns {"1": [what is wrong], ...}; empty lists: fine.
        Raises LimitError after switching an output off."""
        chans = [self._ch(channel)] if channel is not None else range(1, self.n_channels + 1)
        out, switched = {}, []
        for c in chans:
            try:
                out[str(c)] = self._guard(c, self._read_channel(c), "was found at")
            except LimitError as e:
                switched.append(str(e))
        if switched:
            raise LimitError("; ".join(switched))
        return out

    @expose
    def get_limits(self) -> dict:
        """The limits each channel's levels are held to, from the server file ({} = none):
        {"1": {"vmax": 1.0, "vmin": -1.0}, ...}.  They cannot be changed over the bus."""
        return {str(c): dict(lim) for c, lim in self.limits.items() if c <= self.n_channels}

    @expose
    def load_arb(self, channel: int, samples, *, frequency: float | None = None, sample_rate: float | None = None,
                 name: str = "insthub", volts: bool = True) -> dict:
        """Upload an arbitrary waveform and play it on a channel.  `samples` is one period, as an
        array of floats.  volts=True: they are the voltages to put out (into the load setting), so
        amplitude and offset are set from their range; volts=False: a shape in -1..1 played with
        the channel's present amplitude and offset.  Give `frequency` (Hz: the whole array once per
        period) or `sample_rate` (Sa/s: point by point where the instrument can, else frequency =
        sample_rate / points).  Checked against the limits first.  Returns the channel's settings."""
        c = self._ch(channel)
        data = np.asarray(samples, dtype=float).ravel()
        lo_n, hi_n = self.arb_points
        if not lo_n <= data.size <= hi_n:
            raise ValueError(f"an arbitrary waveform here has {lo_n} to {hi_n} points, not {data.size}")
        if not np.all(np.isfinite(data)):
            raise ValueError("samples must be finite numbers")
        if frequency is not None and sample_rate is not None:
            raise ValueError("give frequency or sample_rate, not both")
        cur = self._read_channel(c)
        level: dict = {}
        if volts:
            hi, lo = float(data.max()), float(data.min())
            if hi - lo <= 0:
                raise ValueError("the samples are all the same: use shape='dc' with that offset")
            level = {"amplitude": hi - lo, "offset": (hi + lo) / 2}
            norm = (data - level["offset"]) / (level["amplitude"] / 2)
        else:
            peak = float(np.max(np.abs(data)))
            if peak > 1 + 1e-9:
                raise ValueError(f"with volts=False the samples must lie within -1..1 (peak {peak:g})")
            norm = data
        target = common.prospective({**cur, "shape": "arb"}, level)
        if frequency is not None:
            target["frequency"] = float(frequency)
        elif sample_rate is not None:
            target["frequency"] = float(sample_rate) / data.size
        self._check(c, target, "this waveform")
        self._errors()
        self._upload_arb(c, np.clip(norm, -1.0, 1.0), str(name))
        changes = {"shape": "arb", **level}
        point_by_point = sample_rate is not None and self._set_arb_rate(c, float(sample_rate))
        if sample_rate is not None and not point_by_point:
            changes["frequency"] = float(sample_rate) / data.size
        elif frequency is not None:
            if cur.get("sample_rate") is not None:
                self._set_arb_rate(c, None)
            changes["frequency"] = float(frequency)
        cur = self._read_channel(c)
        self._apply(c, self._ordered({k: v for k, v in changes.items() if k != "shape" or cur.get("shape") != "arb"},
                                     cur), cur)
        errors = self._errors()
        got = self._read_channel(c)
        self._check_readback(c, got)
        self._raise_errors(c, errors, got)
        return got

    # ------------------------------------------------------------ for drivers
    def to_codes(self, norm: np.ndarray) -> np.ndarray:
        """A shape in -1..1 as the DAC codes this make takes (int arrays, arb_codes range)."""
        lo, hi = self.arb_codes
        mid, half = (hi + lo) / 2, (hi - lo) / 2
        return np.round(mid + np.clip(norm, -1, 1) * half).astype(np.int64)
