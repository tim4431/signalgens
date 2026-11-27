"""The signal generators as insthub devices.  The server is defined in instruments.toml:

    .venv/bin/insthub serve instruments.toml                              # foreground; Ctrl-C to stop
    .venv/bin/insthub service install instruments.toml --name signalgens  # or in the background

Every @expose method of a driver becomes a command of the same name, with the same arguments
and results (Siglent's get_basic_wave, set_burst, upload_wave, ...).  The common commands
(signalgens.common), the same on every make, also keep the device's state up to date:

    settings(channel=None)          the settings, read now (all, or one channel)
    configure(channel, **settings)  shape="sine", frequency=1e3, amplitude=0.5, ... ; returns the
                                    channel read back (the instrument rounds and clamps)
    output(channel, on=None)        switch the output (checked against the limits), or read it
    outputs_off()                   every output off
    restore(settings)               put back a settings() snapshot
    load_arb(channel, samples, ...) upload an arbitrary waveform and play it
    get_limits()                    the limits from the server file

The stream "state" has the model, one line per channel (ch1, ch2: what it puts out), the
address, the settings and the link status.  While the device is open, a periodic task reads
one channel every `refresh_s` seconds (default 2; 0 = never), so that changes made on the
front panel show within a few seconds; a channel it finds outside its limits with its output
on is switched off (the state's `note` says so).  It stops when the session closes (insthub
release then really lets go of the instrument) and starts again on the next command.

Two servers must not talk to one generator at once (their commands would interleave), so
`open()` refuses an address that another insthub server on this computer already holds.
"""
from __future__ import annotations

import inspect
import os

import insthub

from . import common
from .base import LINK_ERRORS, InstrumentError
from .drivers import load_driver
from .generator import Generator

_CONFIGURE_META = {
    "channel": {"min": 1},
    "shape": {"choices": [*common.SHAPES, "triangle"]},
    "frequency": {"unit": "Hz", "min": 0}, "period": {"unit": "s", "min": 0},
    "amplitude": {"unit": "Vpp", "min": 0}, "offset": {"unit": "V"}, "high": {"unit": "V"}, "low": {"unit": "V"},
    "phase": {"unit": "deg", "min": -360, "max": 360},
    "duty": {"unit": "%", "min": 0, "max": 100}, "symmetry": {"unit": "%", "min": 0, "max": 100},
    "width": {"unit": "s", "min": 0}, "rise": {"unit": "s", "min": 0}, "fall": {"unit": "s", "min": 0},
    "delay": {"unit": "s"}, "stdev": {"unit": "V", "min": 0}, "mean": {"unit": "V"},
    "load": {"choices": ["highz", 50]}, "polarity": {"choices": list(common.POLARITIES)},
}


def other_holder(resource: str) -> str | None:
    """'device on server (pid N)' if another insthub server on this computer (another process)
    already has a signal generator at this address, else None."""
    for srv in insthub.discover():
        if srv.get("pid") == os.getpid():
            continue
        for name in srv.get("devices", []):
            try:
                d = insthub.device(name, (srv.get("addresses") or [None])[0]).bus.with_timeout(1).describe()
            except Exception:
                continue
            if d.get("extension") == SignalGenerator.extension and d.get("address") == resource:
                return f"'{name}' on the server '{srv.get('server')}' (pid {srv.get('pid')})"
    return None


class SignalGenerator(insthub.Wrapped):
    """One function / arbitrary waveform generator on the bus.  `model` is a key of
    signalgens.drivers.DRIVERS ("siglent_sdg", "keysight_33500", "rigol_dg", "tektronix_afg",
    "simulated", ...) or "package.module:Class"."""

    extension = "signalgens"                       # = the manifest's id (insthub-extension.toml)
    extension_version = "0.1"                      # = the manifest's version
    link_errors = LINK_ERRORS
    reconnect_interval = 1.0
    dangerous = ("scpi_write", "scpi_query", "scpi_query_block")   # any SCPI string, past the limits
    streams = {"state": "model, one line per channel (ch1, ch2, ...), settings (signalgens.common), link status"}

    def __init__(self, name: str, model: str, resource: str = "simulator", limits: dict | None = None,
                 refresh_s: float = 2.0, **options):
        cls = load_driver(model)
        if not issubclass(cls, Generator):
            raise TypeError(f"{cls.__name__} is not a signalgens Generator")
        common.parse_limits(limits, 8)             # a wrong limits table stops the server at start
        self.address = resource
        self.simulated = bool(getattr(cls, "simulated", False))
        self.emulator = None
        if self.simulated and "emulator" not in options:
            # The simulated instrument outlives reconnects, as a real one keeps its settings.
            self.emulator = options["emulator"] = cls.new_emulator(**options)
        self.refresh_s = float(refresh_s)
        super().__init__(cls, name, kwargs={"name": name, "resource": resource, "limits": limits, **options},
                         include=cls.exposed_method_names(), close="disconnect")
        self._settings: dict = {}
        self._next_channel = 1

    # --- session ---------------------------------------------------------------------
    def open(self) -> None:
        if not self.simulated:
            holder = other_holder(self.address)
            if holder is not None:
                raise RuntimeError(f"another insthub server already holds {self.address}: {holder}. Use that "
                                   "one (insthub.device(...)) instead of a second connection to the instrument")
        try:
            super().open()                          # creates the driver object ...
            t = self.target
            t.connect()                             # ... which would otherwise connect on first use
            ident = t.identify()
            self._settings = t.settings()
            n = t.n_channels
            # In this order: insthub's window shows the first plain values on the device's tile.
            state = {"model": ident["model"]}
            state.update(self._lines())
            state.update(address=t.resource, vendor=ident["manufacturer"], firmware=ident["firmware"],
                         channels=n, simulated=self.simulated, idn=t.idn_string, link_error=None, note=None,
                         settings=self._settings, limits=t.get_limits())
            self._describe_ranges(t)
        except Exception as e:
            self.set_state(link_error=f"{type(e).__name__}: {e}")
            raise
        self.set_state(**state)
        if self.refresh_s > 0:
            self.tasks["_refresh"].start(self.refresh_s)

    def close(self) -> None:
        self.tasks["_refresh"].stop()               # else it would reopen a released instrument
        t = self.target
        if t is not None and t.last_error:          # closed after a link error (any command): say so
            self.set_state(link_error=t.last_error)
        super().close()

    def _describe_ranges(self, t: Generator) -> None:
        """Units and ranges for the window and agents: the channel count, the model's top
        frequency, and the limits when every channel has the same ones."""
        self.set_meta("configure.channel", min=1, max=t.n_channels)
        for cmd in ("output", "settings", "load_arb"):
            self.set_meta(f"{cmd}.channel", min=1, max=t.n_channels)
        fmax = (t.spec.get("max_frequency") or {}).get("sine")
        if fmax:
            self.set_meta("configure.frequency", max=fmax)
        lims = [t.limits.get(c, {}) for c in range(1, t.n_channels + 1)]
        if lims and all(lim == lims[0] for lim in lims) and lims[0]:
            lim = lims[0]
            for key in ("offset", "high", "low", "mean"):
                self.set_meta(f"configure.{key}", min=lim.get("vmin"), max=lim.get("vmax"))
            if "max_amplitude" in lim:
                self.set_meta("configure.amplitude", max=lim["max_amplitude"])
            if "max_frequency" in lim:
                self.set_meta("configure.frequency", max=min(lim["max_frequency"], fmax or lim["max_frequency"]))

    # --- state ---------------------------------------------------------------------------
    def _lines(self) -> dict:
        return {f"ch{c}": common.summary(ch) for c, ch in sorted(self._settings.get("channels", {}).items())}

    def _merge(self, part: dict, note: str | None = None) -> None:
        self._settings = common.merge(self._settings, part)
        self.set_state(settings=self._settings, note=note, link_error=None, **self._lines())

    def _channel_part(self, c, ch: dict) -> dict:
        return {"channels": {str(int(c)): ch}}

    @insthub.periodic(2.0, enabled=False)
    def _refresh(self) -> None:
        """Read one channel (in turn), to catch changes made on the front panel."""
        t = self.target
        if t is None:
            return
        c = self._next_channel
        self._next_channel = c % t.n_channels + 1
        note = None
        try:
            part = t.settings(c)
            new = part["channels"][str(c)]
            if new.get("output") and common.limit_problems(new, t.limits.get(c, {})):
                try:                                # changed on the front panel beyond its limits
                    t.check_limits(c)
                except common.LimitError as e:
                    note = str(e)
                    self.log.warning("%s", e)
                part = t.settings(c)
        except LINK_ERRORS as e:
            self.set_state(link_error=f"{type(e).__name__}: {e}")
            raise
        old = self._settings.get("channels", {}).get(str(c))
        new = part["channels"][str(c)]
        if old is not None and old != new:
            self.log.info("channel %d changed on the instrument", c)
        if old != new or note:
            self._merge(part, note=note)

    # --- the common commands ---------------------------------------------------------------
    @insthub.command(params={"channel": {"min": 1}})
    def settings(self, channel: int | None = None) -> dict:
        """All settings in the common vocabulary (signalgens.common), read now; with `channel`
        only that channel is read again (the others as last read).  Hz, Vpp, V, deg, %, s."""
        if channel is None:
            self._settings = self.target.settings()
            self._merge({})
        else:
            self._merge(self.target.settings(channel))
        return self._settings

    def configure(self, channel: int = 1, **settings) -> dict:
        try:
            got = self.target.configure(channel, **settings)
        except common.LimitError:
            self._merge(self.target.settings(channel))   # a read-back may have switched it off
            raise
        except LINK_ERRORS:
            raise
        except Exception:
            self._merge(self.target.settings(channel))   # a refused value may have left others changed
            raise
        diffs = self.target.last_differences
        self._merge(self._channel_part(channel, got), note="; ".join(diffs) if diffs else None)
        return got

    configure.__signature__ = inspect.signature(Generator.configure)
    configure.__doc__ = Generator.configure.__doc__
    configure = insthub.command(params=_CONFIGURE_META)(configure)

    @insthub.command(params={"channel": {"min": 1}})
    def output(self, channel: int = 1, on: bool | None = None) -> bool:
        """Switch a channel's output on or off (on: only if its present levels are within its
        limits); without `on`, say whether it is on.  Returns the state read back."""
        try:
            return self.target.output(channel, on)
        finally:
            self._merge(self.target.settings(channel))

    @insthub.command
    def outputs_off(self) -> list:
        """Every output off, at once.  Returns each channel's state (False = off)."""
        try:
            return self.target.outputs_off()
        finally:
            self._merge(self.target.settings())

    @insthub.command
    def restore(self, settings: dict) -> dict:
        """Put back what settings() returned (all channels, or those given): outputs to be off go
        off first, then each channel's settings, then the outputs to be on; each channel checked
        against its limits.  Returns the settings read back."""
        try:
            self._settings = self.target.restore(settings)
        finally:
            self._merge(self.target.settings())
        return self._settings

    @insthub.command(params={"channel": {"min": 1}, "frequency": {"unit": "Hz", "min": 0},
                             "sample_rate": {"unit": "Sa/s", "min": 0}})
    def load_arb(self, channel: int, samples, frequency: float | None = None, sample_rate: float | None = None,
                 name: str = "insthub", volts: bool = True) -> dict:
        """Upload an arbitrary waveform (one period, an array of floats) and play it on a channel.
        volts=True: the samples are the voltages to put out; volts=False: a shape in -1..1 at the
        present amplitude and offset.  Give frequency (Hz, the whole array once per period) or
        sample_rate (Sa/s, point by point where the instrument can).  Checked against the limits."""
        try:
            got = self.target.load_arb(channel, samples, frequency=frequency, sample_rate=sample_rate, name=name,
                                       volts=volts)
        finally:
            self._merge(self.target.settings(channel))
        return got

    @insthub.command(concurrent=True)
    def get_limits(self) -> dict:
        """The limits each channel's levels are held to, from the server file ({} = none).
        They cannot be changed over the bus."""
        t = self.target
        if t is None:
            raise InstrumentError("not open yet")
        return {str(c): dict(lim) for c, lim in t.limits.items() if c <= t.n_channels}   # no lock: read-only