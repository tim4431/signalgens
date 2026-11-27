"""Siglent SDG function / arbitrary waveform generators: one driver for every series.

    SDG800 (805/810/830)  SDG1000 (1010/1025/1050)  SDG5000 (5082/5122/5162)     the legacy series
    SDG1000X (1032X/1062X)  SDG1000X Plus (1022X/1032X/1062X Plus)  SDG2000X (2042X/2082X/2122X)
    SDG3000X  SDG6000X / X-E (6022X/6032X/6052X)  SDG7000A (7032A/7052A/7102A)

The series is read from *IDN? when the driver connects (`series_of`), and decides which commands
are sent: an SDG answers nothing at all to a query it does not know, and that silence would be a
timeout, which drops the connection.  Commands follow Siglent's "SDG Series Programming Guide"
PG02_E05C (and the SDG1000X Plus, SDG6000X and SDG7000A guides).

Checked on an SDG2042X, firmware 2.01.01.38R4, over the raw socket (port 5025), 2026-11-26:
  * Every reply echoes its header: 'C2:BSWV WVTP,SINE,FRQ,1000HZ,PERI,0.001S,AMP,1V,AMPVRMS,
    0.3535Vrms,AMPDBM,0dBm,MAX_OUTPUT_AMP,20V,OFST,0V,HLEV,0.5V,LLEV,-0.5V,PHSE,0'.  Numbers
    carry units ('1000HZ', '8.4e-09S'), except a pulse's WIDTH and DLY ('WIDTH,0.0002').
    CHDR does not exist on this series (only SDG800/1000/5000 have it).
  * A query takes 1 to 6 ms; a setting about 35 ms (75 ms for several in one BSWV; 70 to 110 ms
    for a BTWV STATE).  A SETTING THAT ARRIVES WHILE THE SDG IS STILL CARRYING OUT THE ONE BEFORE
    IS DROPPED, with no error: BSWV WVTP,SQUARE sent right after BTWV STATE,OFF, and BTWV TRSR,MAN
    right after BTWV STATE,ON, were lost; with *OPC? (or any query) after each, none was.  *OPC?
    answers once the setting before it is done (31 ms after a BSWV), so every setting the driver
    sends is followed by *OPC?.
  * Values out of range are clamped without an error: FRQ 100 MHz became 40 MHz, AMP 30 V
    became 20 V, OFST 20 V became 9.5 V (HLEV at the 10 V limit).  An unknown BSWV parameter
    and the shapes PRBS and IQ (which this series lacks) are ignored, also without an error.
    So configure() reads every change back and reports what differs.
  * SYST:ERR? works ('0,"No error"', '-113,"Undefined header;C2:FOO 1"') although no SDG guide
    lists it, and only reports unknown commands.  Other series are asked once per connection.
  * Changing the load setting keeps the output and rescales every displayed level by
    R/(R+50): AMP 1 V, OFST 0.5 V at HiZ read AMP 0.5 V, OFST 0.25 V after LOAD,50.
  * Any BSWV WVTP (even the shape it has) ends a modulation, sweep or burst; other BSWV
    parameters do not.  configure() never resends the shape a channel has, and reports a mode
    that a change ended.
  * MDWV / SWWV / BTWV ignore parameters sent while their STATE is OFF (AM DEPTH stayed 100),
    and partly ignore several parameters in one command (BTWV GATE_NCYC,NCYC,TRSR,MAN kept
    TRSR,INT).  So STATE,ON goes first, then one parameter per command.  Burst cycles are TIME.
  * AM: the output's peak is OFST +- (1 + DEPTH/100) * AMP/2, measured on a scope (1 Vpp
    carrier: +-1.0 V at 100 %, +-1.1 V at 120 %); DSBAM peaks at AMP/2.  The limits use this.
  * WVDT uploads (16-bit little-endian, -32768..32767 for -AMP/2..+AMP/2) arrive whole even
    with 0x0A bytes in the data, and read back equal (WVDT? USER,name).  A user waveform
    reads 'C2:ARWV NAME,insthub.bin'.  In DDS mode the SDG resamples it to 16384 points.
  * SRATE MODE,TARB,VALUE,1000000 takes 430 ms; then FRQ reads sample rate / points.
  * SCDP: a 480x272 BMP (391734 bytes, 80 ms), followed by one newline.

Not checked on hardware: every other series.  Their differences come from the guides:
legacy series reply in the old *IDN format and have CHDR and CMR? instead of SYST:ERR?; the
SDG1000 calls a noise's deviation VAR; the SDG1000X treats a 0x0A byte inside WVDT data as the
end of the command (the driver nudges those codes by one step); the SDG7000A has no SWWV and
uses SRATE MODE,AFG/AWG; PRBS exists on the 1000X Plus, 6000X and 7000A.
"""
from __future__ import annotations

import logging
import re
import struct
import time
from dataclasses import dataclass

import numpy as np
from pyvisa.errors import VisaIOError

from .. import common
from ..base import InstrumentError, expose, fmt, parse_number
from ..generator import Generator

log = logging.getLogger("signalgens")

_BASIC = ("sine", "square", "ramp", "pulse", "noise", "dc", "arb")


@dataclass(frozen=True)
class Series:
    """What one SDG series has, as far as the driver needs to know."""

    name: str
    channels: int = 2
    legacy: bool = False            # SDG800/1000/5000: old *IDN?, CHDR, CMR? instead of SYST:ERR?
    shapes: tuple = _BASIC
    syst_err: bool | None = None    # SYST:ERR? answers; None: ask once per connection
    true_arb: bool = False          # C<n>:SRATE MODE,TARB,VALUE,<Sa/s>
    sweep: bool = True              # C<n>:SWWV (the SDG7000A has a :SWEep tree instead)
    phase_mode: bool = True         # MODE PHASE-LOCKED | INDEPENDENT
    noise_stdev: str = "STDEV"      # the SDG1000 says VAR
    lf_in_upload: bool = True       # False: a 0x0A byte in WVDT data ends the command (SDG1000X)
    upload: bool = True             # WVDT WVNM,... (the legacy series write numbered slots: not written)
    arb_points: tuple = (8, 16384)
    max_load: float = 100000.0
    channel_prefix: bool = True     # C1:BSWV (SDG800: BSWV)
    checked: str = ""               # what was run on an instrument of this series


SERIES = {
    "SDG800": Series("SDG800", channels=1, legacy=True, syst_err=False, sweep=True, phase_mode=False,
                     upload=False, arb_points=(2, 16384), max_load=50.0, channel_prefix=False),
    "SDG1000": Series("SDG1000", legacy=True, syst_err=False, phase_mode=False, noise_stdev="VAR", upload=False,
                      max_load=10000.0),
    "SDG5000": Series("SDG5000", legacy=True, syst_err=False, phase_mode=False, upload=False, max_load=50.0),
    "SDG1000X": Series("SDG1000X", lf_in_upload=False, arb_points=(2, 16384)),
    "SDG1000X Plus": Series("SDG1000X Plus", shapes=(*_BASIC, "prbs"), arb_points=(24, 8_388_608)),
    "SDG2000X": Series("SDG2000X", syst_err=True, true_arb=True, arb_points=(8, 8_388_608),
                       checked="SDG2042X, firmware 2.01.01.38R4, 2026-11-26"),
    "SDG3000X": Series("SDG3000X", shapes=(*_BASIC, "prbs"), true_arb=True, arb_points=(32, 8_388_608)),
    "SDG6000X": Series("SDG6000X", shapes=(*_BASIC, "prbs"), true_arb=True, arb_points=(32, 20_000_000)),
    "SDG7000A": Series("SDG7000A", shapes=(*_BASIC, "prbs"), sweep=False, arb_points=(24, 32_768)),
}

#: Top frequencies (Hz) by model: sine, square, pulse, ramp (datasheets; MHz below).
_MHZ = {
    "SDG805": (5, 5, 5, 0.3), "SDG810": (10, 10, 5, 0.3), "SDG830": (30, 10, 5, 0.3),
    "SDG1005": (5, 5, 5, 0.3), "SDG1010": (10, 10, 5, 0.3), "SDG1020": (20, 20, 5, 0.3),
    "SDG1025": (25, 25, 5, 0.3), "SDG1050": (50, 25, 5, 0.3),
    "SDG5082": (80, 30, 20, 2), "SDG5122": (120, 40, 30, 3), "SDG5162": (160, 50, 40, 4),
    "SDG1032X": (30, 30, 12.5, 0.5), "SDG1062X": (60, 60, 12.5, 0.5),
    "SDG1022X PLUS": (25, 20, 20, 2), "SDG1032X PLUS": (30, 20, 20, 2), "SDG1062X PLUS": (60, 20, 20, 2),
    "SDG2042X": (40, 25, 25, 1), "SDG2082X": (80, 25, 25, 1), "SDG2122X": (120, 25, 25, 1),
    "SDG6022X": (200, 80, 80, 5), "SDG6032X": (350, 120, 150, 5), "SDG6052X": (500, 120, 150, 5),
    "SDG7032A": (350, 100, 100, 10), "SDG7052A": (500, 150, 150, 10), "SDG7102A": (1000, 240, 312.5, 10),
}
_MODEL_RE = re.compile(r"SDG\s*(\d{3,4})\s*([A-Z])?\s*(-E)?\s*(PLUS)?", re.IGNORECASE)


def parse_model(idn: str) -> str:
    """The model in an *IDN? reply, either format: 'SDG2042X', 'SDG1062X Plus', 'SDG6022X-E',
    'SDG5162' ('*IDN SDG, SDG5162, 120465, ...' or 'Siglent Technologies,SDG2042X,...')."""
    best = ""
    for m in _MODEL_RE.finditer(idn or ""):
        digits, letter, e, plus = m.groups()
        model = f"SDG{digits}{(letter or '').upper()}{'-E' if e else ''}{' Plus' if plus else ''}"
        if len(model) > len(best):
            best = model
    return best


def series_of(model: str) -> Series | None:
    """The series of a model name from parse_model, or None if it is not an SDG we know."""
    m = _MODEL_RE.match(model or "")
    if not m:
        return None
    digits, letter, _e, plus = m.groups()
    letter = (letter or "").upper()
    if len(digits) == 3:
        return SERIES["SDG800"]
    first = digits[0]
    if not letter:
        return SERIES["SDG1000"] if first == "1" else SERIES["SDG5000"] if first == "5" else None
    if letter == "A":
        return SERIES["SDG7000A"] if first == "7" else None
    if first == "1":
        return SERIES["SDG1000X Plus"] if plus else SERIES["SDG1000X"]
    return {"2": SERIES["SDG2000X"], "3": SERIES["SDG3000X"], "6": SERIES["SDG6000X"]}.get(first)


def model_spec(model: str) -> dict:
    """Top frequencies of a model (Hz), when the datasheet is in _MHZ."""
    mhz = _MHZ.get((model or "").upper().replace("-E", ""))
    if not mhz:
        return {}
    return {"max_frequency": dict(zip(("sine", "square", "pulse", "ramp"), (v * 1e6 for v in mhz)))}


# ------------------------------------------------------------------------------- reply parsing
def body(reply: str, header: str = "") -> str:
    """A reply without its echo header: 'C2:BSWV WVTP,SINE,...' -> 'WVTP,SINE,...'.  Takes the
    header given, else a first word that has no comma ('ROSC INT,10MOUT,OFF' -> 'INT,10MOUT,OFF');
    a reply without a header ('ON', from VOLTPRT?) stays as it is."""
    text = reply.strip()
    if header and text.upper().startswith(header.upper()):
        return text[len(header):].strip()
    head, sep, rest = text.partition(" ")
    if sep and "," not in head:
        return rest.strip()
    return text


def pairs(text: str) -> dict:
    """'WVTP,SINE,FRQ,1000HZ' -> {'WVTP': 'SINE', 'FRQ': '1000HZ'} (keys upper case)."""
    toks = [t.strip() for t in text.split(",")]
    return {toks[i].upper(): toks[i + 1] for i in range(0, len(toks) - 1, 2)}


MOD_TYPES = ("AM", "DSBAM", "DSBSC", "FM", "PM", "PWM", "ASK", "FSK", "PSK")


def sections(text: str, markers=(*MOD_TYPES, "CARR")) -> dict:
    """A reply with bare section words between its pairs, in any order:
    'STATE,ON,AM,MDSP,SINE,FRQ,100HZ,CARR,WVTP,SINE' ->
    {'': {'STATE': 'ON'}, 'AM': {'MDSP': 'SINE', 'FRQ': '100HZ'}, 'CARR': {'WVTP': 'SINE'}}."""
    out: dict = {"": {}}
    cur = out[""]
    toks = [t.strip() for t in text.split(",")]
    i = 0
    while i < len(toks):
        t = toks[i].upper()
        if t in markers:
            cur = out.setdefault(t, {})
            i += 1
        elif i + 1 < len(toks):
            cur[t] = toks[i + 1]
            i += 2
        else:
            i += 1
    return out


def number_or_word(text: str):
    """'1000HZ' -> 1000.0, '0' -> 0.0, 'SINE' -> 'SINE'."""
    try:
        return parse_number(text) if re.match(r"\s*[-+]?(\d|\.\d)", text) else text
    except InstrumentError:
        return text


def _words(params: dict) -> dict:
    return {k: number_or_word(v) for k, v in params.items()}


def _send_value(value) -> str:
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    if isinstance(value, (int, float)):
        return fmt(value)
    return str(value).strip().upper() if str(value).isidentifier() else str(value).strip()


_SHAPE_TO = {"sine": "SINE", "square": "SQUARE", "ramp": "RAMP", "pulse": "PULSE", "noise": "NOISE", "dc": "DC",
             "arb": "ARB", "prbs": "PRBS"}
_KEY_TO = {"frequency": "FRQ", "amplitude": "AMP", "offset": "OFST", "high": "HLEV", "low": "LLEV", "phase": "PHSE",
           "duty": "DUTY", "symmetry": "SYM", "width": "WIDTH", "rise": "RISE", "fall": "FALL", "delay": "DLY",
           "stdev": "STDEV", "mean": "MEAN"}
_WAVE = ("frequency", "amplitude", "offset", "high", "low")


class SiglentSDG(Generator):
    """A Siglent SDG generator, any series (see the module docstring)."""

    driver_name = "Siglent SDG"
    default_timeout_s = 5.0
    series: Series = SERIES["SDG2000X"]          # until *IDN? says which
    model = ""
    shape_keys = {
        "sine": (*_WAVE, "phase"), "square": (*_WAVE, "phase", "duty"), "ramp": (*_WAVE, "phase", "symmetry"),
        "pulse": (*_WAVE, "width", "duty", "rise", "fall", "delay"), "noise": ("stdev", "mean"),
        "dc": ("offset",), "arb": (*_WAVE, "phase", "arb"), "prbs": _WAVE,
    }
    arb_codes = (-32768, 32767)
    #: Seconds to wait for SYST:ERR? when asking whether a series has it.
    probe_timeout_s = 1.5

    def __init__(self, name: str, resource: str, **options):
        super().__init__(name, resource, **options)
        self._syst_err: bool | None = None
        self._builtin: dict | None = None        # built-in waveform name (lower) -> index
        self._uploaded: dict[int, str] = {}      # channel -> name of the waveform load_arb put there

    # ------------------------------------------------------------ connection
    def on_connect(self) -> None:
        self.model = parse_model(self.idn_string or "")
        series = series_of(self.model)
        if series is None:
            log.warning("%s: %r does not look like a Siglent SDG; using the SDG2000X commands", self.name,
                        self.idn_string)
            series = SERIES["SDG2000X"]
        self.series = series
        self.n_channels = series.channels
        self.shapes = series.shapes
        self.arb_points = series.arb_points
        self.spec = model_spec(self.model)
        self._builtin = None
        self._syst_err = series.syst_err
        if self._syst_err is None:
            self._syst_err = self._probe("SYST:ERR?")
        if self._syst_err:
            stale = self._errors()
            if stale:
                log.info("%s: error queue held %s; cleared", self.name, stale)

    def _probe(self, query: str) -> bool:
        """Whether the instrument answers `query` (it says nothing to one it does not know)."""
        old = self._res.timeout
        self._res.timeout = int(self.probe_timeout_s * 1000)
        try:
            self._query(query)
            return True
        except VisaIOError:
            log.info("%s: no answer to %s: this %s does not have it", self.name, query, self.model)
            return False
        finally:
            self._res.timeout = old

    # ------------------------------------------------------------ I/O helpers
    def _c(self, c: int) -> str:
        return f"C{c}:" if self.series.channel_prefix else ""

    def _ask(self, query: str) -> str:
        """A query's reply without its header."""
        return body(self._query(query), query.split("?")[0].strip())

    def _params(self, query: str) -> dict:
        return pairs(self._ask(query))

    def _errors(self) -> list[str]:
        """The error queue, read and cleared, without the -108 'Parameter not allowed' entries the
        SDG leaves behind commands that worked (WVDT?, ARWV, SRATE, ...): those are logged only."""
        errors = self._errors_raw()
        spurious = [e for e in errors if e.lstrip().startswith("-108")]
        if spurious:
            log.debug("%s: ignored %s", self.name, spurious)
        return [e for e in errors if e not in spurious]

    def _errors_raw(self) -> list[str]:
        """The error queue, read and cleared: SYST:ERR? where it answers, CMR? on the legacy series."""
        if self.series.legacy:
            code = parse_number(self._ask("CMR?"))
            return [] if code == 0 else [f"CMR {int(code)}"]
        if not self._syst_err:
            return []
        out = []
        for _ in range(20):
            reply = self._query("SYST:ERR?")
            if reply.split(",", 1)[0].strip().lstrip("+-") in ("0", ""):
                break
            out.append(reply)
        return out

    def _sync(self) -> None:
        """Wait until the instrument has carried out what was sent (it works through them in order)."""
        self._query("*OPC?")

    def _send(self, cmd: str) -> None:
        """A setting, then *OPC?: the SDG drops a setting that arrives while it is still carrying out
        the one before (checked 2026-11-26), and *OPC? answers only once that one is done."""
        self._write(cmd)
        self._query("*OPC?")

    # ------------------------------------------------------------ the common primitives
    def _read_channel(self, c: int) -> dict:
        bswv = self._params(f"{self._c(c)}BSWV?")
        shape_word = bswv.get("WVTP", "").upper()
        try:
            shape = common.norm_shape(shape_word)
        except ValueError:
            shape = shape_word.lower()
        outp = self._output(c)
        ch: dict = {"output": outp["state"], "shape": shape}
        takes = self.shape_keys.get(shape, ())
        for key in ("frequency", "amplitude", "offset", "high", "low", "phase", "duty", "symmetry", "width", "rise",
                    "fall", "delay"):
            word = _KEY_TO[key]
            if key in takes and word in bswv:
                ch[key] = parse_number(bswv[word])
        if shape == "noise":
            sd = bswv.get(self.series.noise_stdev, bswv.get("STDEV"))
            if sd is not None:
                ch["stdev"] = parse_number(sd)
            if "MEAN" in bswv:
                ch["mean"] = parse_number(bswv["MEAN"])
            if bswv.get("BANDSTATE", "").upper() == "ON" and "BANDWIDTH" in bswv:
                ch["bandwidth"] = parse_number(bswv["BANDWIDTH"])
        if shape == "arb":
            ch["arb"] = self._arb_name(c)
            if self.series.true_arb:
                sr = self._params(f"{self._c(c)}SRATE?")
                if sr.get("MODE", "").upper() == "TARB" and "VALUE" in sr:
                    ch["sample_rate"] = parse_number(sr["VALUE"])
        ch["load"] = outp["load"]
        ch["polarity"] = outp["polarity"]
        ch.update(self._mode(c))
        return ch

    def _output(self, c: int) -> dict:
        """'C1:OUTP ON,LOAD,HZ,POWERON_STATE,0,PLRT,NOR' -> {state, load, polarity}."""
        text = self._ask(f"{self._c(c)}OUTP?")
        state, _, rest = text.partition(",")
        p = pairs(rest)
        load = p.get("LOAD", "HZ").upper()
        return {"state": state.strip().upper() == "ON",
                "load": "highz" if load in ("HZ", "HIGHZ", "HIZ") else common.norm_load(parse_number(load)),
                "polarity": "inverted" if p.get("PLRT", "NOR").upper().startswith("INV") else "normal"}

    def _mode(self, c: int) -> dict:
        """{"mode": "continuous" | "am" ... | "sweep" | "burst"} (and "am_depth" in % under AM)."""
        md = sections(self._ask(f"{self._c(c)}MDWV?"))
        state = {**md.get("", {}), **{k: v for s in md.values() for k, v in s.items() if k == "STATE"}}
        if state.get("STATE", "OFF").upper() == "ON":
            kind = next((t for t in MOD_TYPES if t in md), None)
            if kind:
                out = {"mode": {"DSBSC": "dsbam"}.get(kind, kind.lower())}
                if kind == "AM" and "DEPTH" in md["AM"]:
                    out["am_depth"] = parse_number(md["AM"]["DEPTH"])
                return out
        if self.series.sweep and self._ask(f"{self._c(c)}SWWV?").upper().startswith("STATE,ON"):
            return {"mode": "sweep"}
        if self._ask(f"{self._c(c)}BTWV?").upper().startswith("STATE,ON"):
            return {"mode": "burst"}
        return {"mode": "continuous"}

    def _apply(self, c: int, changes: dict, current: dict) -> None:
        p = self._c(c)
        for key, value in changes.items():
            if key == "load":
                self._send(f"{p}OUTP LOAD,{'HZ' if value == 'highz' else fmt(min(value, self.series.max_load))}")
            elif key == "polarity":
                self._send(f"{p}OUTP PLRT,{'INVT' if value == 'inverted' else 'NOR'}")
            elif key == "shape":
                self._send(f"{p}BSWV WVTP,{_SHAPE_TO[value]}")
            elif key == "arb":
                self._select_arb(c, value)
            elif key == "stdev":
                self._send(f"{p}BSWV {self.series.noise_stdev},{fmt(value)}")
            else:
                self._send(f"{p}BSWV {_KEY_TO[key]},{fmt(value)}")
        self._sync()

    def _write_output(self, c: int, on: bool) -> None:
        self._send(f"{self._c(c)}OUTP {'ON' if on else 'OFF'}")
        self._sync()

    def _read_system(self) -> dict:
        rosc = self._ask("ROSC?").split(",")            # 'INT,10MOUT,OFF'
        out = {"reference": "external" if rosc[0].strip().upper().startswith("EXT") else "internal"}
        p = pairs(",".join(rosc[1:]))
        if "10MOUT" in p:
            out["reference_out"] = p["10MOUT"].upper() == "ON"
        if self.series.phase_mode:
            out["phase_mode"] = self._ask("MODE?").strip().lower()
        return out

    # ------------------------------------------------------------ arbitrary waveforms
    def _builtins(self) -> dict:
        """Built-in waveforms, {name in lower case: index}, from STL? (read once per connection)."""
        if self._builtin is None:
            self._builtins_named()
        return self._builtin

    def _user_waves(self) -> list[str]:
        toks = [t.strip() for t in self._ask("STL? USER").split(",")]
        return [t for t in toks[1:] if t] if toks and toks[0].upper() == "WVNM" else [t for t in toks if t]

    def _arb_name(self, c: int) -> str:
        p = self._params(f"{self._c(c)}ARWV?")            # 'INDEX,2,NAME,StairUp' or 'NAME,insthub.bin'
        name = p.get("NAME", "")
        return name[:-4] if name.lower().endswith(".bin") else name

    def _select_arb(self, c: int, name) -> None:
        text = str(name).strip()
        if text.upper().startswith("M") and text[1:].isdigit():
            text = text[1:]
        if text.isdigit():
            self._send(f"{self._c(c)}ARWV INDEX,{int(text)}")
            return
        index = self._builtins().get(text.lower())
        if index is not None:
            self._send(f"{self._c(c)}ARWV INDEX,{index}")
            return
        users = self._user_waves()
        match = next((u for u in users if u.lower() in (text.lower(), f"{text.lower()}.bin")), None)
        if match is None:
            raise ValueError(f"no arbitrary waveform named {text!r}: user waveforms {users or 'none'}; "
                             "built-in: list_waveforms()")
        self._send(f"{self._c(c)}ARWV NAME,{match[:-4] if match.lower().endswith('.bin') else match}")

    #: Seconds to wait after an upload, per 100 kB of data, before the next command.  On firmware
    #: 2.01.01.38R4/39R7 the LAN service hung after about three uploads of 170-210 kB in one power
    #: cycle (reported for an SDG2122X): the first command after an upload is the one at risk.
    upload_settle_s_per_100kB = 1.0
    #: The smallest upload sent: an empty or tiny one reportedly bricked an SDG at its next boot.
    min_upload_bytes = 16

    def _upload_arb(self, c: int, norm: np.ndarray, name: str) -> None:
        if not self.series.upload:
            raise InstrumentError(f"uploading to a {self.series.name} (numbered user slots) is not written yet")
        name = re.sub(r"[^A-Za-z0-9_]", "_", name)[:24] or "insthub"
        codes = self.to_codes(norm)
        if not self.series.lf_in_upload:
            codes = avoid_byte(codes, 0x0A)
        data = codes.astype("<i2").tobytes()
        if len(data) < self.min_upload_bytes or len(data) % 2:
            raise ValueError(f"refusing an upload of {len(data)} bytes: at least {self.min_upload_bytes // 2} points")
        if b"WAVEDATA," in data:
            raise InstrumentError("the samples happen to contain the bytes 'WAVEDATA,': change one point slightly")
        if self.resource.upper().endswith("::INSTR") and self.visa_library == "@py" and len(data) > 1000:
            raise InstrumentError(
                "pyvisa-py splits writes over VXI-11 (::INSTR) so that the SDG takes the next command for "
                "more wave data (pyvisa-py issue #311): use the raw socket, TCPIP0::<address>::5025::SOCKET")
        cur = self._params(f"{self._c(c)}BSWV?")
        freq = parse_number(cur.get("FRQ", "1000"))
        amp = parse_number(cur.get("AMP", "1"))
        ofst = parse_number(cur.get("OFST", "0"))
        head = f"{self._c(c)}WVDT WVNM,{name},FREQ,{fmt(freq)},AMPL,{fmt(amp)},OFST,{fmt(ofst)},PHASE,0,WAVEDATA,"
        self._write_raw(head.encode("latin-1") + data + b"\n")
        time.sleep(self.upload_settle_s_per_100kB * len(data) / 100e3)
        self._sync()
        self._send(f"{self._c(c)}ARWV NAME,{name}")
        self._sync()
        self._uploaded[c] = name

    def _set_arb_rate(self, c: int, sample_rate: float | None) -> bool:
        if not self.series.true_arb:
            return False
        if sample_rate is None:
            self._send(f"{self._c(c)}SRATE MODE,DDS")
        else:
            self._send(f"{self._c(c)}SRATE MODE,TARB,VALUE,{fmt(sample_rate)}")
        self._sync()
        name = self._uploaded.get(c)
        if name and self._arb_name(c).lower() != name.lower():   # TARB may fall back to a built-in
            self._send(f"{self._c(c)}ARWV NAME,{name}")
            self._sync()
        return True

    # ------------------------------------------------------------ limits for the vendor commands
    def _check_vendor(self, c: int, cur: dict, **changes) -> None:
        """Check a vendor command's changes (in the common words) against the limits."""
        self._check(c, common.prospective(cur, changes), "this change")

    # ------------------------------------------------------------ Siglent's own commands
    @expose
    def get_basic_wave(self, channel: int = 1) -> dict:
        """The basic wave as the SDG says it (BSWV?): {'WVTP': 'SINE', 'FRQ': 1000.0, 'AMP': 1.0, ...}."""
        return _words(self._params(f"{self._c(self._ch(channel))}BSWV?"))

    @expose
    def set_basic_wave(self, channel: int = 1, **params) -> dict:
        """Set BSWV parameters by Siglent's names, one command each, in the order given:
        set_basic_wave(1, WVTP="SINE", FRQ=1e3, AMP=0.5, OFST=0).  Checked against the limits.
        Returns get_basic_wave() (the SDG clamps silently: read what it set)."""
        c = self._ch(channel)
        named = {k.upper(): v for k, v in params.items()}
        back = {v: k for k, v in _KEY_TO.items()}
        asked = {back[k]: float(v) for k, v in named.items() if k in back}
        if "WVTP" in named:
            asked["shape"] = common.norm_shape(named["WVTP"])
        self._check_vendor(c, self._read_channel(c), **asked)
        for k, v in named.items():
            self._send(f"{self._c(c)}BSWV {k},{_send_value(v)}")
        self._sync()
        return self.get_basic_wave(c)

    @expose
    def get_output(self, channel: int = 1) -> dict:
        """OUTP? as the SDG says it: {'STATE': 'ON', 'LOAD': 'HZ', 'PLRT': 'NOR', ...}."""
        state, _, rest = self._ask(f"{self._c(self._ch(channel))}OUTP?").partition(",")
        return {"STATE": state.strip(), **_words(pairs(rest))}

    def _set_section(self, c: int, cmd: str, state: bool | None, kind: str | None, params: dict) -> None:
        """STATE,ON first, then each parameter in a command of its own (with the type word for
        MDWV), then STATE,OFF: the SDG drops what it gets while the state is off."""
        p = f"{self._c(c)}{cmd}"
        if state:
            self._send(f"{p} STATE,ON")
        prefix = f"{kind.upper()}," if kind else ""
        if kind and not params:
            self._send(f"{p} {kind.upper()}")
        for k, v in params.items():
            self._send(f"{p} {prefix}{k.upper()},{_send_value(v)}")
        if state is False:
            self._send(f"{p} STATE,OFF")
        self._sync()

    @expose
    def get_modulation(self, channel: int = 1) -> dict:
        """MDWV? as sections: {'STATE': 'ON', 'type': 'AM', 'AM': {'DEPTH': 50.0, ...}, 'CARR': {...}}."""
        md = sections(self._ask(f"{self._c(self._ch(channel))}MDWV?"))
        out = {k: number_or_word(v) for k, v in md.pop("", {}).items()}
        for kind, params in md.items():
            if kind != "CARR":
                out["type"] = kind
            out[kind] = _words(params)
        return out

    @expose
    def set_modulation(self, channel: int = 1, state: bool | None = None, type: str | None = None,
                       **params) -> dict:
        """Modulation (MDWV), by Siglent's names.  type: AM, DSBAM, FM, PM, PWM, ASK, FSK, PSK; params
        of that type: SRC (INT/EXT/CH1/CH2), MDSP (SINE/SQUARE/TRIANGLE/UPRAMP/DNRAMP/NOISE/ARB), FRQ
        (Hz), DEPTH (%, AM), DEVI (Hz for FM, deg for PM), KFRQ, HFRQ (FSK), PLRT (PSK).
        set_modulation(1, True, "AM", FRQ=100, DEPTH=50); set_modulation(1, False) to stop.  The
        limits count an AM's peak, offset +- (1 + DEPTH/100) * amplitude/2."""
        c = self._ch(channel)
        cur = self._read_channel(c)
        named = {k.upper(): v for k, v in params.items()}
        if state is not False:
            kind = (type or "").upper() or None
            mode = kind.lower() if kind else cur.get("mode")
            if mode == "am" or kind == "AM":
                depth = float(named.get("DEPTH", cur.get("am_depth") if cur.get("mode") == "am" else 100.0))
                self._check(c, {**cur, "mode": "am", "am_depth": depth}, "this modulation")
            if "DEVI" in named and kind in ("FM", None) and cur.get("frequency") is not None:
                self._check(c, {**cur, "frequency": cur["frequency"] + float(named["DEVI"])}, "this deviation")
        self._set_section(c, "MDWV", state, type, named)
        return self.get_modulation(c)

    @expose
    def get_sweep(self, channel: int = 1) -> dict:
        """SWWV? as the SDG says it: {'STATE': 'ON', 'TIME': 1.0, 'START': 500.0, 'STOP': 1500.0, ...,
        'CARR': {...}}."""
        if not self.series.sweep:
            raise InstrumentError(f"the {self.series.name} has no SWWV (it uses a :SWEep tree): use scpi_query")
        s = sections(self._ask(f"{self._c(self._ch(channel))}SWWV?"), markers=("CARR",))
        return {**_words(s.get("", {})), "CARR": _words(s.get("CARR", {}))}

    @expose
    def set_sweep(self, channel: int = 1, state: bool | None = None, **params) -> dict:
        """Frequency sweep (SWWV), by Siglent's names: TIME (s), START, STOP, CENTER, SPAN (Hz), SWMD
        (LINE/LOG/STEP), DIR (UP/DOWN/UP_DOWN), TRSR (INT/EXT/MAN), TRMD (ON/OFF: trigger out), EDGE,
        MARK_STATE, MARK_FREQ.  set_sweep(1, True, START=1e3, STOP=1e4, TIME=0.5).  START and STOP
        are held to the channel's max_frequency limit."""
        if not self.series.sweep:
            raise InstrumentError(f"the {self.series.name} has no SWWV (it uses a :SWEep tree): use scpi_write")
        c = self._ch(channel)
        named = {k.upper(): v for k, v in params.items()}
        cur = self._read_channel(c)
        for k in ("START", "STOP"):
            if k in named:
                self._check(c, {**cur, "frequency": float(named[k])}, f"sweep {k.lower()}")
        if "CENTER" in named:
            top = float(named["CENTER"]) + float(named.get("SPAN", 0)) / 2
            self._check(c, {**cur, "frequency": top}, "this sweep")
        self._set_section(c, "SWWV", state, None, named)
        return self.get_sweep(c)

    @expose
    def get_burst(self, channel: int = 1) -> dict:
        """BTWV? as the SDG says it: {'STATE': 'ON', 'PRD': 0.001, 'TIME': 5.0, 'GATE_NCYC': 'NCYC', ...}."""
        s = sections(self._ask(f"{self._c(self._ch(channel))}BTWV?"), markers=("CARR",))
        return {**_words(s.get("", {})), "CARR": _words(s.get("CARR", {}))}

    @expose
    def set_burst(self, channel: int = 1, state: bool | None = None, **params) -> dict:
        """Burst (BTWV), by Siglent's names: GATE_NCYC (NCYC/GATE), TIME (cycles, or INF), PRD (s,
        internal trigger period), TRSR (INT/EXT/MAN), DLAY (s), STPS (start phase, deg), PLRT (gate
        polarity), TRMD (RISE/FALL/OFF: trigger out), EDGE.  set_burst(1, True, TIME=3, PRD=0.01);
        trigger(1) fires a manual one."""
        c = self._ch(channel)
        self._set_section(c, "BTWV", state, None, {k.upper(): v for k, v in params.items()})
        return self.get_burst(c)

    @expose
    def trigger(self, channel: int = 1) -> None:
        """A manual trigger (MTRIG) for the channel's burst, or its sweep."""
        c = self._ch(channel)
        what = "SWWV" if self._mode(c)["mode"] == "sweep" else "BTWV"
        self._send(f"{self._c(c)}{what} MTRIG")

    @expose
    def list_waveforms(self, user: bool = False) -> list:
        """The stored arbitrary waveforms: built-in ones as [{'index': 2, 'name': 'StairUp'}, ...]
        (sorted by index), or with user=True the names of the uploaded ones."""
        if user:
            return self._user_waves()
        self._builtin = None
        return sorted(({"index": i, "name": n} for n, i in self._builtins_named().items()), key=lambda d: d["index"])

    def _builtins_named(self) -> dict:
        toks = [t.strip() for t in self._ask("STL?").split(",")]
        out = {}
        for i in range(0, len(toks) - 1, 2):
            if toks[i].upper().startswith("M") and toks[i][1:].isdigit():
                out[toks[i + 1]] = int(toks[i][1:])
        self._builtin = {n.lower(): i for n, i in out.items()}
        return out

    @expose
    def read_waveform(self, name: str) -> np.ndarray:
        """An uploaded waveform's samples as the SDG holds them (int16 codes, -32768..32767)."""
        self._write(f"WVDT? USER,{name}")
        res = self._res
        head = b""
        while b"WAVEDATA," not in head:
            head += res.read_bytes(1)
            if len(head) > 512:
                raise InstrumentError(f"no WAVEDATA in the reply to WVDT? (starts {head[:60]!r})")
        text = head.decode("latin-1")
        m = re.search(r"LENGTH,\s*([\d.]+)\s*(K?)B", text, re.IGNORECASE)
        if not m:
            raise InstrumentError(f"no LENGTH in {text!r}")
        n = int(float(m.group(1)) * (1024 if m.group(2) else 1))
        data = res.read_bytes(n)
        res.read_bytes(1)                                # the newline after the data
        if self._syst_err:
            self._errors()                               # it leaves a stale -108 behind
        return np.frombuffer(data, dtype="<i2").copy()

    @expose
    def get_sample_rate(self, channel: int = 1) -> dict:
        """TrueArb (SRATE?): {'MODE': 'DDS'} or {'MODE': 'TARB', 'VALUE': 1e6}."""
        if not self.series.true_arb:
            raise InstrumentError(f"the {self.series.name} has no SRATE in this driver")
        return _words(self._params(f"{self._c(self._ch(channel))}SRATE?"))

    @expose
    def set_sample_rate(self, channel: int = 1, sample_rate: float | None = None) -> dict:
        """Play the arbitrary waveform point by point at sample_rate (Sa/s, TrueArb), or with None
        back in DDS mode (resampled to the frequency).  Returns get_sample_rate()."""
        c = self._ch(channel)
        if not self._set_arb_rate(c, sample_rate):
            raise InstrumentError(f"the {self.series.name} has no TrueArb in this driver")
        return self.get_sample_rate(c)

    @expose
    def get_sync(self, channel: int = 1) -> dict:
        """The rear SYNC output of a channel: {'state': 'OFF', 'TYPE': 'CH2'}."""
        state, _, rest = self._ask(f"{self._c(self._ch(channel))}SYNC?").partition(",")
        return {"state": state.strip(), **_words(pairs(rest))}

    @expose
    def set_sync(self, channel: int = 1, on: bool = True, type: str | None = None) -> dict:
        """Switch the SYNC output of a channel; type: CH1, CH2, MOD_CH1, MOD_CH2."""
        c = self._ch(channel)
        self._send(f"{self._c(c)}SYNC {'ON' if on else 'OFF'}" + (f",TYPE,{type.upper()}" if type else ""))
        self._sync()
        return self.get_sync(c)

    @expose
    def set_reference(self, source: str = "internal", output_10mhz: bool | None = None) -> dict:
        """The 10 MHz reference: 'internal' or 'external' (ROSC INT/EXT), and whether the rear 10 MHz
        output is on.  Affects every channel.  Returns the system settings."""
        self._send(f"ROSC {'EXT' if str(source).upper().startswith('EXT') else 'INT'}")
        if output_10mhz is not None:
            self._send(f"ROSC 10MOUT,{'ON' if output_10mhz else 'OFF'}")
        self._sync()
        return self._read_system()

    @expose
    def set_phase_mode(self, mode: str = "phase-locked") -> dict:
        """'phase-locked' (the channels keep their phase relation) or 'independent'.  Both channels."""
        if not self.series.phase_mode:
            raise InstrumentError(f"the {self.series.name} has no MODE command")
        self._send(f"MODE {'INDEPENDENT' if str(mode).upper().startswith('IND') else 'PHASE-LOCKED'}")
        self._sync()
        return self._read_system()

    @expose
    def align_phases(self) -> None:
        """EQPHASE: restart both channels in phase."""
        self._send("EQPHASE")
        self._sync()

    @expose
    def copy_channel(self, source: int, destination: int) -> dict:
        """Copy every setting of one channel to another (PACP), checked against the destination's
        limits.  Returns the destination's settings."""
        src, dst = self._ch(source), self._ch(destination)
        if src == dst:
            raise ValueError("source and destination are the same channel")
        self._check(dst, self._read_channel(src), f"copying channel {src}")
        self._send(f"PACP C{dst},C{src}")
        self._sync()
        got = self._read_channel(dst)
        self._check_readback(dst, got)
        return got

    @expose
    def scpi_write(self, command: str) -> None:
        """Send a raw command with no reply, then *OPC? (the SDG drops a command that comes while it
        is still busy with the one before).  Bypasses the output limits."""
        self.on_raw_command(command)
        self._send(command)

    @expose
    def reset(self) -> None:
        """*RST: factory defaults on EVERY channel, outputs off."""
        self._send("*RST")
        self._sync()
        self._builtin = None

    @expose
    def screenshot(self) -> bytes:
        """The screen as BMP bytes (SCDP)."""
        self._write("SCDP")
        head = self._res.read_bytes(6)
        if head[:2] != b"BM":
            raise InstrumentError(f"unexpected screenshot header {head!r}")
        size = struct.unpack("<I", head[2:6])[0]
        data = head + self._res.read_bytes(size - 6)
        old = self._res.timeout
        try:                                             # one newline follows the image
            self._res.timeout = 300
            self._res.read_bytes(1)
        except VisaIOError:
            pass
        finally:
            self._res.timeout = old
        return data

    @expose
    def get_errors(self) -> list[str]:
        """The error queue, read and cleared, all of it (SYST:ERR?, or CMR? on the legacy series).
        The SDG only reports unknown commands there (and spurious -108s): values out of range are
        clamped without an error."""
        return self._errors_raw()

    @expose
    def series_info(self) -> dict:
        """Which series the driver took this SDG for, and what it uses of it."""
        s = self.series
        return {"model": self.model, "series": s.name, "channels": s.channels, "shapes": list(s.shapes),
                "true_arb": s.true_arb, "sweep": s.sweep, "error_queue": bool(self._syst_err) or s.legacy,
                "arb_points": list(s.arb_points), "spec": self.spec, "checked_on_hardware": s.checked or None}


def avoid_byte(codes: np.ndarray, byte: int) -> np.ndarray:
    """Codes moved by the least amount so that neither byte of their 16-bit little-endian form is
    `byte` (the SDG1000X ends a WVDT command at a 0x0A byte, even inside the data)."""
    out = codes.astype(np.int64).copy()
    u = out & 0xFFFF
    low = (u & 0xFF) == byte
    out[low] += np.where(out[low] < 32767, 1, -1)            # 0x..0A -> 0x..0B (one step)
    u = out & 0xFFFF
    high = (u >> 8) == byte
    lo_edge = (byte << 8) - 1                                  # 0x09FF
    hi_edge = (byte + 1) << 8                                  # 0x0B00
    v = u[high]
    moved = np.where(v - lo_edge <= hi_edge - v, lo_edge, hi_edge)
    signed = np.where(moved >= 0x8000, moved - 0x10000, moved)
    out[high] = signed
    return out

