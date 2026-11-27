"""What every signal generator driver here offers in the same words, so that one bus device
(signalgens.bus.SignalGenerator), insthub's window, AI agents and any script drive every make
alike.  Plain Python: no insthub, no VISA.

Each driver keeps its own vendor methods (Siglent's get_basic_wave / set_modulation / ...,
whose arguments follow the instrument's command set).  On top of those, every driver is a
signalgens.generator.Generator, which offers in this module's words:

    settings(channel=None) -> dict      read from the instrument now: all channels, or one
    configure(channel, **settings)      change any of CHANNEL_KEYS; returns the channel read back
    output(channel, on=None) -> bool    switch the output, or say whether it is on
    outputs_off()                       every output off
    restore(settings)                   put back what settings() returned
    load_arb(channel, samples, ...)     upload an arbitrary waveform and play it

Normalized settings (every value in SI units, phases in degrees, duty and symmetry in %):

    {"model": "SDG2042X",
     "channels": {"1": {"output": False, "shape": "sine", "frequency": 1000.0, "amplitude": 4.0,
                        "offset": 0.0, "high": 2.0, "low": -2.0, "phase": 0.0,
                        "load": "highz", "polarity": "normal", "mode": "continuous"},
                  "2": {...}},
     "system": {"reference": "internal"}}

Conventions, the same on every make:
  * channel keys are strings "1", "2", ... (msgpack and JSON keys); arguments take ints;
  * a channel has only the keys its shape takes (SHAPE_KEYS: no duty on a sine), plus
    output, shape, load, polarity and mode, and what a driver adds (arb, sample_rate, ...);
  * `amplitude` is peak-to-peak volts and `high` / `low` the levels, both as the instrument
    displays them for its `load` setting.  The instrument assumes that load: into high-Z a
    generator set for 50 ohm puts out TWICE the displayed voltage;
  * `load` is a number of ohms (50.0) or "highz";
  * `mode` (read only) is "continuous", a modulation ("am", "fm", "pm", "fsk", "ask", "psk",
    "dsbam", "pwm"), "sweep" or "burst".  Change it with the driver's own commands.  Under AM,
    `am_depth` (%) says how far the peaks go beyond the carrier: offset +- (1 + depth/100) *
    amplitude/2 (measured on an SDG2042X); the limits count that;
  * changing `load` changes what the levels mean, not the output: the instrument rescales every
    displayed level by R/(R + 50) (50 ohm source).  configure() sends the load first, and
    predicts that rescale for the levels it does not set.

Limits.  A server file can give each channel a window its levels must stay in, for a
generator wired to something delicate (an amplifier input, a piezo, a laser driver):

    limits = { ch1 = { vmax = 1.0, vmin = -1.0 }, all = { max_amplitude = 5.0 } }

Every change made through the common words and the drivers' own level-changing commands is
checked before anything is sent (LimitError), output(on=True) checks the present levels, and
a read-back outside the window switches the output off.  Raw SCPI (scpi_write, marked
dangerous on the bus) bypasses them.  Limits can only be set where the driver is made (the
server file), never over the bus.
"""
from __future__ import annotations

import math

# ------------------------------------------------------------------------------- the words
SHAPES = ("sine", "square", "ramp", "pulse", "noise", "dc", "arb", "prbs")
MODES = ("continuous", "am", "fm", "pm", "fsk", "ask", "psk", "dsbam", "pwm", "sweep", "burst")
POLARITIES = ("normal", "inverted")
#: What configure() takes, besides the channel.
CHANNEL_KEYS = ("output", "shape", "frequency", "amplitude", "offset", "high", "low", "phase", "duty", "symmetry",
                "width", "rise", "fall", "delay", "stdev", "mean", "load", "polarity", "arb")
#: Keys settings() may report that configure() does not take.
READ_ONLY_KEYS = ("mode", "am_depth", "sample_rate", "period", "bandwidth")
LEVEL_KEYS = ("amplitude", "offset", "high", "low", "stdev", "mean")

UNITS = {"frequency": "Hz", "amplitude": "Vpp", "offset": "V", "high": "V", "low": "V", "phase": "°",
         "duty": "%", "symmetry": "%", "width": "s", "rise": "s", "fall": "s", "delay": "s", "stdev": "Vrms",
         "mean": "V", "sample_rate": "Sa/s", "period": "s", "bandwidth": "Hz"}

_WAVE = ("frequency", "amplitude", "offset", "high", "low")
#: The keys each shape takes, by default.  A driver narrows or widens this (Driver.shape_keys):
#: Siglent's noise takes stdev and mean, Keysight's amplitude and offset.
SHAPE_KEYS = {
    "sine": (*_WAVE, "phase"),
    "square": (*_WAVE, "phase", "duty"),
    "ramp": (*_WAVE, "phase", "symmetry"),
    "pulse": (*_WAVE, "width", "duty", "rise", "fall", "delay"),
    "noise": ("stdev", "mean"),
    "dc": ("offset",),
    "arb": (*_WAVE, "phase", "arb"),
    "prbs": _WAVE,
}
#: Keys every channel has, whatever its shape.
ALWAYS_KEYS = ("output", "shape", "load", "polarity")

#: Noise has no hard peak: for the limits, its levels are mean +- this many standard deviations.
NOISE_PEAK_SIGMAS = 4.0

_SHAPE_ALIASES = {
    "SIN": "sine", "SINE": "sine", "SINUSOID": "sine", "SINUSOIDAL": "sine",
    "SQU": "square", "SQUARE": "square", "SQ": "square",
    "RAMP": "ramp", "RAMPUP": "ramp", "SAW": "ramp", "SAWTOOTH": "ramp", "TRI": "ramp", "TRIANGLE": "ramp",
    "PULS": "pulse", "PULSE": "pulse",
    "NOIS": "noise", "NOISE": "noise",
    "DC": "dc",
    "ARB": "arb", "ARBITRARY": "arb", "USER": "arb", "EMEM": "arb", "EMEMORY": "arb", "EMEM1": "arb",
    "EFIL": "arb", "EFILE": "arb",
    "PRBS": "prbs", "PRBS7": "prbs",
}
_TRIANGLES = ("TRI", "TRIANGLE")


class LimitError(ValueError):
    """A change would take a channel outside the limits its server file sets."""


def _word(text) -> str:
    return str(text).strip().upper()


def norm_shape(text) -> str:
    """'SIN', 'Sine', 'sinusoid' -> 'sine'; 'USER' -> 'arb'; 'TRI' -> 'ramp' (see shape_extras)."""
    w = _word(text)
    if w in _SHAPE_ALIASES:
        return _SHAPE_ALIASES[w]
    raise ValueError(f"unknown shape {text!r}; use one of {', '.join(SHAPES)} (or triangle)")


def shape_extras(text) -> dict:
    """What a shape name brings besides the shape: a triangle is a ramp at 50 % symmetry."""
    return {"symmetry": 50.0} if _word(text) in _TRIANGLES else {}


def norm_load(value) -> float | str:
    """50, '50', '50 ohm' -> 50.0; 'highz', 'HZ', 'INF', 9.9e37, inf -> 'highz'."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        v = float(value)
    else:
        w = _word(value).replace(" ", "").replace("-", "").replace("OHMS", "").replace("OHM", "").replace("Ω", "")
        if w in ("HZ", "HIGHZ", "HIZ", "HIGH", "INF", "INFINITY", "INFINITE", "OPEN"):
            return "highz"
        try:
            v = float(w)
        except ValueError:
            raise ValueError(f"unknown load {value!r}; use a number of ohms (50) or 'highz'") from None
    if math.isinf(v) or v >= 1e30:
        return "highz"
    if not v > 0:
        raise ValueError(f"load must be positive ohms or 'highz', not {value!r}")
    return v


def norm_polarity(text) -> str:
    w = _word(text)
    if w in ("NORMAL", "NORM", "NOR", "POS", "POSITIVE", "NON-INVERTED", "NONINVERTED"):
        return "normal"
    if w in ("INVERTED", "INVERT", "INVT", "INV", "NEG", "NEGATIVE"):
        return "inverted"
    raise ValueError(f"unknown polarity {text!r}; use normal or inverted")


def norm_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    w = _word(value)
    if w in ("ON", "1", "TRUE", "YES"):
        return True
    if w in ("OFF", "0", "FALSE", "NO"):
        return False
    raise ValueError(f"not on/off: {value!r}")


# ------------------------------------------------------------------------------- requests
def _close(a: float, b: float, rel: float = 1e-9) -> bool:
    return abs(a - b) <= rel * max(abs(a), abs(b), 1e-12)


def clean_request(asked: dict, shape_keys: dict | None = None, current_shape: str | None = None) -> dict:
    """configure()'s keyword arguments, normalized: None dropped, words normalized, numbers made
    floats, `period` turned into `frequency`, a triangle into a ramp at 50 %, and amplitude/offset
    given together with high/low checked for agreeing.  Keys that the shape (the new one, else
    the present one) does not take are an error naming those it does."""
    shape_keys = shape_keys or SHAPE_KEYS
    kw = {k: v for k, v in asked.items() if v is not None}
    unknown = sorted(k for k in kw if k not in CHANNEL_KEYS and k != "period")
    if unknown:
        raise TypeError(f"unknown settings {unknown}; known: {', '.join(CHANNEL_KEYS)} (and period)")
    out: dict = {}
    if "shape" in kw:
        out.update(shape_extras(kw["shape"]))
        out["shape"] = norm_shape(kw["shape"])
    for k, v in kw.items():
        if k in ("shape",):
            continue
        if k == "output":
            out[k] = norm_bool(v)
        elif k == "load":
            out[k] = norm_load(v)
        elif k == "polarity":
            out[k] = norm_polarity(v)
        elif k == "arb":
            out[k] = str(v)
        elif k == "period":
            p = float(v)
            if not p > 0:
                raise ValueError(f"period must be positive, not {v!r}")
            f = 1.0 / p
            if "frequency" in kw and not _close(float(kw["frequency"]), f, 1e-6):
                raise ValueError(f"frequency {kw['frequency']} and period {v} disagree; give one of them")
            out["frequency"] = f
        else:
            x = float(v)
            if not math.isfinite(x):
                raise ValueError(f"{k} must be a finite number, not {v!r}")
            out[k] = x
    if ("amplitude" in out or "offset" in out) and ("high" in out or "low" in out):
        amp, off = out.get("amplitude"), out.get("offset")
        hi, lo = out.get("high"), out.get("low")
        if None in (amp, off, hi, lo) or not (_close(off + amp / 2, hi, 1e-6) and _close(off - amp / 2, lo, 1e-6)):
            raise ValueError("give either amplitude and offset, or high and low, not both")
        del out["high"], out["low"]
    if "amplitude" in out and out["amplitude"] < 0:
        raise ValueError(f"amplitude is peak to peak, so not negative: {out['amplitude']}")
    for k in ("frequency", "width", "stdev"):
        if k in out and out[k] < 0:
            raise ValueError(f"{k} must not be negative: {out[k]}")
    if "high" in out and "low" in out and out["high"] < out["low"]:
        raise ValueError(f"high ({out['high']} V) is below low ({out['low']} V)")
    shape = out.get("shape", current_shape)
    if shape is not None:
        takes = set(shape_keys.get(shape, ())) | set(ALWAYS_KEYS)
        wrong = sorted(k for k in out if k not in takes)
        if wrong:
            raise ValueError(f"a {shape} does not take {', '.join(wrong)}; it takes "
                             f"{', '.join(k for k in shape_keys.get(shape, ()) if k not in ('high', 'low'))}"
                             " (and high, low), output, load, polarity")
    return out


def levels(ch: dict) -> tuple[float | None, float | None]:
    """(high, low): the highest and lowest voltage the channel's settings put out (as displayed),
    AM peaks included."""
    shape = ch.get("shape")
    if ch.get("mode") == "am" and ch.get("am_depth") is not None and ch.get("amplitude") is not None:
        off, half = ch.get("offset") or 0.0, ch["amplitude"] / 2 * (1 + max(ch["am_depth"], 0.0) / 100)
        return off + half, off - half
    if shape == "dc":
        off = ch.get("offset")
        return off, off
    if shape == "noise" and ch.get("stdev") is not None:
        mean, sd = ch.get("mean") or 0.0, ch["stdev"]
        return mean + NOISE_PEAK_SIGMAS * sd, mean - NOISE_PEAK_SIGMAS * sd
    if ch.get("high") is not None and ch.get("low") is not None:
        return ch["high"], ch["low"]
    if ch.get("amplitude") is not None:
        off = ch.get("offset") or 0.0
        return off + ch["amplitude"] / 2, off - ch["amplitude"] / 2
    return None, None


def load_gain(load) -> float:
    """The fraction of the open-circuit voltage a load gets from a 50 ohm source (High-Z: 1)."""
    return 1.0 if load in (None, "highz") else float(load) / (float(load) + 50.0)


def rescaled(ch: dict, new_load) -> dict:
    """A channel's displayed levels after its load setting becomes new_load (the output stays)."""
    f = load_gain(new_load) / load_gain(ch.get("load"))
    out = dict(ch, load=new_load)
    if abs(f - 1) > 1e-12:
        for k in LEVEL_KEYS:
            if isinstance(out.get(k), (int, float)) and not isinstance(out.get(k), bool):
                out[k] = out[k] * f
    return out


def prospective(current: dict, asked: dict) -> dict:
    """What a channel will be after `asked` (from clean_request) is applied to `current`:
    amplitude/offset and high/low kept consistent with each other, and the levels not asked for
    rescaled when the load setting changes (the load is sent first)."""
    if "load" in asked and asked["load"] != current.get("load"):
        current = rescaled(current, asked["load"])
    out = {**current, **{k: v for k, v in asked.items() if k not in ("amplitude", "offset", "high", "low")}}
    if "amplitude" in asked or "offset" in asked:
        amp = asked.get("amplitude", current.get("amplitude"))
        off = asked.get("offset", current.get("offset")) or 0.0
        out["offset"] = off
        if amp is not None:
            out.update(amplitude=amp, high=off + amp / 2, low=off - amp / 2)
    elif "high" in asked or "low" in asked:
        hi = asked.get("high", current.get("high"))
        lo = asked.get("low", current.get("low"))
        if hi is None or lo is None:
            raise ValueError("high and low: the present one is not known, give both")
        if hi < lo:
            raise ValueError(f"high ({hi} V) would be below low ({lo} V)")
        out.update(high=hi, low=lo, amplitude=hi - lo, offset=(hi + lo) / 2)
    return out


def level_order(current: dict, asked: dict) -> list[str]:
    """In which order to send the level keys present in `asked`, so that no step in between
    leaves the instrument's range: a smaller amplitude before a new offset, a larger one after;
    a higher high before raising low, a lower low before lowering high."""
    keys = [k for k in ("amplitude", "offset", "high", "low", "stdev", "mean") if k in asked]
    if "amplitude" in keys and "offset" in keys:
        shrinking = asked["amplitude"] <= (current.get("amplitude") or 0.0)
        keys.remove("amplitude")
        keys.insert(0 if shrinking else keys.index("offset") + 1, "amplitude")
    if "high" in keys and "low" in keys:
        # Moving up: high first (it stays above the present low), then low.  Moving down: low
        # first (it stays below the present high), then high.  No step has high below low.
        cur_low = current.get("low")
        if cur_low is not None and asked["low"] > cur_low:
            keys.remove("low")
            keys.insert(keys.index("high") + 1, "low")
        else:
            keys.remove("high")
            keys.insert(keys.index("low") + 1, "high")
    return keys


# ------------------------------------------------------------------------------- limits
LIMIT_KEYS = ("vmax", "vmin", "max_amplitude", "max_frequency")


def parse_limits(spec: dict | None, channels: int = 4) -> dict[int, dict]:
    """A server file's `limits` table -> {channel: {key: value}}.  Its keys are "ch1".."chN"
    (or 1..N) and "all"; a channel's own entry wins over "all"."""
    out: dict[int, dict] = {c: {} for c in range(1, channels + 1)}
    if not spec:
        return out
    if not isinstance(spec, dict):
        raise TypeError(f"limits should be a table such as {{ ch1 = {{ vmax = 1.0 }} }}, not {spec!r}")

    def checked(where: str, table) -> dict:
        if not isinstance(table, dict):
            raise TypeError(f"limits.{where} should be a table of {', '.join(LIMIT_KEYS)}, not {table!r}")
        bad = sorted(k for k in table if k not in LIMIT_KEYS)
        if bad:
            raise TypeError(f"limits.{where}: unknown {bad}; known: {', '.join(LIMIT_KEYS)}")
        return {k: float(v) for k, v in table.items()}

    for key, table in spec.items():
        if str(key).lower() == "all":
            for c in out:
                out[c] = {**checked("all", table), **out[c]}
            continue
        w = str(key).lower()
        c = int(w[2:]) if w.startswith("ch") and w[2:].isdigit() else int(w) if w.isdigit() else None
        if c is None or c not in out:
            raise TypeError(f"limits: {key!r} is not a channel (ch1..ch{channels}) nor 'all'")
        out[c] = {**out[c], **checked(key, table)}
    for c, lim in out.items():
        if "vmax" in lim and "vmin" in lim and lim["vmax"] < lim["vmin"]:
            raise ValueError(f"limits for channel {c}: vmax {lim['vmax']} is below vmin {lim['vmin']}")
    return out


def limit_problems(ch: dict, lim: dict) -> list[str]:
    """What in a channel's settings breaks its limits (empty: nothing)."""
    if not lim:
        return []
    probs = []
    hi, lo = levels(ch)
    tol = 1e-9
    if "vmax" in lim and hi is not None and hi > lim["vmax"] + tol:
        probs.append(f"high level {format_si(hi, 'V')} is above vmax {format_si(lim['vmax'], 'V')}")
    if "vmin" in lim and lo is not None and lo < lim["vmin"] - tol:
        probs.append(f"low level {format_si(lo, 'V')} is below vmin {format_si(lim['vmin'], 'V')}")
    amp = ch.get("amplitude")
    if amp is None and hi is not None and lo is not None and ch.get("shape") != "dc":
        amp = hi - lo
    if "max_amplitude" in lim and amp is not None and amp > lim["max_amplitude"] + tol:
        probs.append(f"amplitude {format_si(amp, 'Vpp')} is above max_amplitude {format_si(lim['max_amplitude'], 'Vpp')}")
    f = ch.get("frequency")
    if "max_frequency" in lim and f is not None and f > lim["max_frequency"] * (1 + 1e-9):
        probs.append(f"frequency {format_si(f, 'Hz')} is above max_frequency {format_si(lim['max_frequency'], 'Hz')}")
    return probs


# ------------------------------------------------------------------------------- comparing
def differences(asked: dict, got: dict) -> list[str]:
    """What the instrument set differently from what was asked (it rounds and clamps silently):
    ['frequency: asked 30 MHz, got 25 MHz'].  Derived levels are not compared."""
    out = []
    for k, v in asked.items():
        if k not in got or got[k] is None:
            continue
        g = got[k]
        if isinstance(v, float) and isinstance(g, (int, float)) and not isinstance(g, bool):
            if not _close(v, float(g), 1e-6) and abs(v - g) > 1e-12:
                unit = UNITS.get(k, "")
                out.append(f"{k}: asked {format_si(v, unit)}, got {format_si(float(g), unit)}")
        elif v != g:
            out.append(f"{k}: asked {v!r}, got {g!r}")
    return out


def restorable(ch: dict) -> dict:
    """A channel's settings as configure() takes them back: without what it only reports, and
    without high/low when amplitude says the same."""
    out = {k: v for k, v in ch.items() if k in CHANNEL_KEYS}
    if "amplitude" in out:
        out.pop("high", None)
        out.pop("low", None)
    return out


def merge(settings: dict, part: dict) -> dict:
    """A copy of `settings` with the sections in `part` replaced (channels one by one)."""
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in settings.items()}
    for k, v in part.items():
        if k == "channels":
            out["channels"] = {**settings.get("channels", {}), **v}
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


# ------------------------------------------------------------------------------- numbers with units
MINUS = "−"
PREFIXES = [(1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p")]


def prefix_for(value: float) -> tuple[float, str]:
    """(scale, prefix) so that 1 <= |value / scale| < 1000 (value 0 or not finite: 1, "")."""
    a = abs(value)
    if a == 0 or not math.isfinite(a):
        return 1.0, ""
    for scale, p in PREFIXES:
        if a >= scale * (1 - 1e-12):
            return scale, p
    return PREFIXES[-1]


def format_si(value: float | None, unit: str, digits: int = 4, sign: bool = False) -> str:
    """'200 mV', '2.112 V', '−640 µs', '1 MHz'.  `digits` significant digits, trailing zeros
    dropped; `sign` writes + for positive values.  Units that take no prefix (%, °) get none."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "—"
    if math.isinf(value):
        return ("−" if value < 0 else "") + "∞"
    s, p = (1.0, "") if unit in ("%", "°", "") else prefix_for(value)
    m = value / s
    if m == 0:
        text = "0"
    else:
        dec = max(0, digits - 1 - math.floor(math.log10(abs(m)) + 1e-12))
        text = f"{m:.{dec}f}"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
    if text in ("-0", "+0"):
        text = "0"
    if text.startswith("-"):
        text = MINUS + text[1:]
    elif sign and m > 0:
        text = "+" + text
    sep = "" if unit in ("%", "°") else " "
    return f"{text}{sep}{p}{unit}"


def format_load(load) -> str:
    return "High-Z" if load == "highz" else format_si(load, "Ω") if isinstance(load, (int, float)) else "—"


def summary(ch: dict) -> str:
    """One line that says what a channel puts out: 'ON  sine 1 kHz, 2 Vpp, +0.5 V (High-Z)'."""
    shape = ch.get("shape", "?")
    parts = [shape if ch.get("mode", "continuous") == "continuous" else f"{shape} ({ch['mode']})"]
    if ch.get("frequency") is not None and shape not in ("dc", "noise"):
        parts[0] += f" {format_si(ch['frequency'], 'Hz')}"
    if shape == "dc":
        parts.append(format_si(ch.get("offset"), "V", sign=True))
    elif shape == "noise" and ch.get("stdev") is not None:
        parts.append(f"{format_si(ch['stdev'], 'Vrms')} on {format_si(ch.get('mean') or 0.0, 'V', sign=True)}")
    elif ch.get("amplitude") is not None:
        parts.append(format_si(ch["amplitude"], "Vpp"))
        if ch.get("offset"):
            parts.append(format_si(ch["offset"], "V", sign=True))
    if shape == "arb" and ch.get("arb"):
        parts.append(f"'{ch['arb']}'")
    state = "ON " if ch.get("output") else "off"
    load = f" ({format_load(ch.get('load'))})" if ch.get("load") is not None else ""
    inv = ", inverted" if ch.get("polarity") == "inverted" else ""
    return f"{state} {', '.join(parts)}{inv}{load}"
