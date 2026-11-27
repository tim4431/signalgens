"""Generators with a standard SCPI command tree: Keysight / Agilent 33500B and 33600A, the
single-channel 33210A / 33220A / 33250A, Rigol DG800 / DG900 / DG1000Z / DG2000 / DG4000, and
Tektronix AFG1000 / AFG3000 / AFG31000.

They share the SCPI-1999 layout (SOURce<n>:FUNCtion, SOURce<n>:FREQuency, SOURce<n>:VOLTage,
OUTPut<n>, SYSTem:ERRor?) and differ in a few words: what each calls a shape, where the pulse
and square settings live, how the load is said, whether a phase is in degrees.  So one class,
ScpiGenerator, reads and writes a channel from a table of commands (CMD), and each make is a
subclass that changes the entries it says differently.

NOT RUN ON ANY OF THESE INSTRUMENTS YET.  Written from the programming manuals (Keysight
33500-90901 and 33220-90002; Rigol DG800 PGB11100-1110, DG1000Z PGB09106-1110, DG4000; Tektronix
077-0743-01, 077-1488-02, 077-1129-02), and tested only against the emulator in signalgens.sim.
Before trusting one, run scripts/check_generator.py on it (read-only) and compare.

A query an instrument does not know is answered with silence, which is a timeout here and drops
the connection: so a command whose existence the manuals did not make certain is left out
(None in CMD) rather than guessed.  What the manuals say about each make:
  * Keysight: numbers '+1.000000000000000E+03'; a high-Z load reads 9.9E+37; changing the load
    rescales the displayed levels; VOLT and VOLT:OFFS can conflict (-221 "Settings conflict"):
    configure() orders them so that no step leaves the range, and raises what SYST:ERR? holds.
    APPLy is not used (it switches the output on and resets duty and symmetry).
  * Rigol: replies '1.000000E+03'; :OUTPn? says ON/OFF; :OUTPn:IMP reads 9.900000E+37 (DG4000:
    INFINITY); the DG1000Z says NORMAL/INVERTED.  A command sent before the previous reply was
    read loses that reply (-410), so every query is read at once, and *OPC? follows the changes.
    Bare numbers only (the DG4000 reads 'MHZ' as millihertz).  The DG800 Pro / DG900 Pro speak a
    Keysight-like set instead: try keysight_33500 on them.
  * Tektronix: the phase is answered in radians (and sent here with DEG); a square has no duty
    (use a pulse); out-of-range values are set to the DEFAULT, not clamped.  The AFG1000 has no
    VOLT:HIGH/LOW, no polarity and no *OPC.
"""
from __future__ import annotations

import logging

import numpy as np

from .. import common
from ..base import InstrumentError, expose, fmt, parse_number
from ..generator import Generator

log = logging.getLogger("signalgens")

_WAVE = ("frequency", "amplitude", "offset", "high", "low")


class ScpiGenerator(Generator):
    """A generator with a standard SCPI command tree.  Subclasses set the dialect."""

    driver_name = "standard SCPI generator"
    #: *IDN? manufacturer words this dialect expects (a mismatch is only a warning).
    makers: tuple = ()
    #: Our shape -> the instrument's word.  Read back, its words go through FROM_SHAPE, then
    #: common.norm_shape; a word neither knows is reported as it is (SINC, HARM, ...).
    TO_SHAPE = {"sine": "SIN", "square": "SQU", "ramp": "RAMP", "pulse": "PULS", "noise": "NOIS", "dc": "DC",
                "arb": "ARB", "prbs": "PRBS"}
    FROM_SHAPE: dict = {}
    #: Command templates.  {s}: the source prefix ('SOUR1:'); {o}: the output ('OUTP1'); {v}: the
    #: value.  A key missing or None: the make has no such setting, and it is never sent.
    CMD = {
        "shape": "{s}FUNC {v}", "shape?": "{s}FUNC?",
        "frequency": "{s}FREQ {v}", "frequency?": "{s}FREQ?",
        "amplitude": "{s}VOLT {v}", "amplitude?": "{s}VOLT?",
        "offset": "{s}VOLT:OFFS {v}", "offset?": "{s}VOLT:OFFS?",
        "high": "{s}VOLT:HIGH {v}", "high?": "{s}VOLT:HIGH?",
        "low": "{s}VOLT:LOW {v}", "low?": "{s}VOLT:LOW?",
        "phase": "{s}PHAS {v}", "phase?": "{s}PHAS?",
        "duty": "{s}FUNC:SQU:DCYC {v}", "duty?": "{s}FUNC:SQU:DCYC?",
        "pulse_duty": "{s}FUNC:PULS:DCYC {v}", "pulse_duty?": "{s}FUNC:PULS:DCYC?",
        "symmetry": "{s}FUNC:RAMP:SYMM {v}", "symmetry?": "{s}FUNC:RAMP:SYMM?",
        "width": "{s}FUNC:PULS:WIDT {v}", "width?": "{s}FUNC:PULS:WIDT?",
        "rise": "{s}FUNC:PULS:TRAN:LEAD {v}", "rise?": "{s}FUNC:PULS:TRAN:LEAD?",
        "fall": "{s}FUNC:PULS:TRAN:TRA {v}", "fall?": "{s}FUNC:PULS:TRAN:TRA?",
        "delay": None, "delay?": None,
        "output": "{o} {v}", "output?": "{o}?",
        "load": "{o}:LOAD {v}", "load?": "{o}:LOAD?",
        "polarity": "{o}:POL {v}", "polarity?": "{o}:POL?",
        "volt_unit": "{s}VOLT:UNIT VPP",
        "reference": None, "reference?": None,
        "error?": "SYST:ERR?",
        "opc?": "*OPC?",
    }
    HIGHZ_WORD = "INF"
    #: Which keys each shape takes here: a noise is set by its peak-to-peak amplitude and offset.
    shape_keys = {**common.SHAPE_KEYS, "noise": _WAVE, "arb": (*_WAVE, "phase", "arb"),
                  "prbs": ("amplitude", "offset", "high", "low")}
    shapes = ("sine", "square", "ramp", "pulse", "noise", "dc")
    #: Channels of each model, by the start of its model name (the longest match wins); else 2.
    MODEL_CHANNELS: dict = {}
    #: Whether the instrument takes a channel suffix (SOUR1:, OUTP1) at all.
    suffixes = True

    # ------------------------------------------------------------ connection
    def on_connect(self) -> None:
        idn = (self.idn_string or "").upper()
        if self.makers and not any(m in idn for m in self.makers):
            log.warning("%s: %r does not look like a %s", self.name, self.idn_string, self.driver_name)
        self.model = self.identify_model()
        best = max((k for k in self.MODEL_CHANNELS if self.model.upper().startswith(k)), key=len, default=None)
        self.n_channels = self.MODEL_CHANNELS[best] if best else type(self).n_channels
        self.dialect()
        stale = self._errors()
        if stale:
            log.info("%s: error queue held %s; cleared", self.name, stale)
        if self._has("volt_unit"):
            for c in range(1, self.n_channels + 1):
                self._write(self.CMD["volt_unit"].format(**self._prefixes(c)))   # amplitudes in Vpp

    def dialect(self) -> None:
        """Hook: adjust CMD (a copy) to the model *IDN? named."""

    def identify_model(self) -> str:
        parts = (self.idn_string or "").split(",")
        return parts[1].strip() if len(parts) > 1 else ""

    def _without(self, *keys: str) -> None:
        """This model has none of these settings (nor their queries)."""
        self.CMD = dict(self.CMD)
        for k in keys:
            self.CMD[k] = None
            self.CMD[f"{k}?"] = None

    # ------------------------------------------------------------ commands from the table
    def _prefixes(self, c: int) -> dict:
        if not self.suffixes:
            return {"s": "", "o": "OUTP"}
        return {"s": f"SOUR{c}:", "o": f"OUTP{c}"}

    def _has(self, key: str) -> bool:
        return bool(self.CMD.get(key))

    def _set(self, c: int, key: str, value) -> None:
        tmpl = self.CMD.get(key)
        if not tmpl:
            raise InstrumentError(f"{self.driver_name} {self.model}: has no {key} setting")
        self._write(tmpl.format(v=value, **self._prefixes(c)))

    def _get(self, c: int, key: str) -> str:
        return self._query(self.CMD[f"{key}?"].format(**self._prefixes(c))).strip().strip('"')

    def _errors(self) -> list[str]:
        """Read the error queue until it says no error: ['-222,"Data out of range"', ...]."""
        if not self._has("error?"):
            return []
        errors = []
        for _ in range(30):
            reply = self._query(self.CMD["error?"])
            code = reply.split(",", 1)[0].strip()
            try:
                if int(float(code)) == 0:
                    break
            except ValueError:
                pass
            errors.append(reply)
        return errors

    def _sync(self) -> None:
        if self._has("opc?"):
            self._query(self.CMD["opc?"])

    # ------------------------------------------------------------ words
    def _shape_from(self, word: str) -> tuple[str, dict]:
        """(our shape, settings the word implies): 'TRI' -> ('ramp', {'symmetry': 50.0})."""
        w = word.strip().strip('"').upper()
        if w in self.FROM_SHAPE:
            return self.FROM_SHAPE[w], {}
        try:
            return common.norm_shape(w), {}
        except ValueError:
            return w.lower(), {}

    def _load_from(self, text: str):
        w = text.strip().upper()
        if w.startswith("INF") or w.startswith("HIGHZ"):
            return "highz"
        return common.norm_load(parse_number(w))

    def _load_to(self, load) -> str:
        return self.HIGHZ_WORD if load == "highz" else fmt(round(load))

    def _polarity_to(self, polarity: str) -> str:
        return "NORM" if polarity == "normal" else "INV"

    def _phase_from(self, text: str) -> float:
        return parse_number(text)

    def _phase_to(self, degrees: float) -> str:
        return fmt(degrees)

    # ------------------------------------------------------------ the common primitives
    def _read_channel(self, c: int) -> dict:
        shape, implied = self._shape_from(self._get(c, "shape"))
        ch: dict = {"output": common.norm_bool(self._get(c, "output")), "shape": shape}
        takes = self.shape_keys.get(shape, ())
        for key in ("frequency", "amplitude", "offset", "high", "low", "phase", "symmetry", "width", "rise", "fall",
                    "delay"):
            if key in takes and self._has(f"{key}?"):
                text = self._get(c, key)
                ch[key] = self._phase_from(text) if key == "phase" else parse_number(text)
        if "duty" in takes:
            key = "pulse_duty" if shape == "pulse" else "duty"
            if self._has(f"{key}?"):
                ch["duty"] = parse_number(self._get(c, key))
        ch.update(implied)
        self._read_extra(c, ch)
        if self._has("load?"):
            ch["load"] = self._load_from(self._get(c, "load"))
        if self._has("polarity?"):
            ch["polarity"] = common.norm_polarity(self._get(c, "polarity"))
        ch["mode"] = "continuous"      # modulation, sweep and burst are not read by these drivers yet
        return ch

    def _read_extra(self, c: int, ch: dict) -> None:
        """Hook: what a make reads besides the table (Keysight's arb name and sample rate)."""

    def _apply(self, c: int, changes: dict, current: dict) -> None:
        shape = changes.get("shape", current.get("shape"))
        for key, value in changes.items():
            if key == "shape":
                word = self.TO_SHAPE.get(value)
                if not word:
                    raise ValueError(f"the {self.model or self.driver_name} has no {value} shape here")
                self._set(c, "shape", word)
            elif key == "load":
                self._set(c, "load", self._load_to(value))
            elif key == "polarity":
                self._set(c, "polarity", self._polarity_to(value))
            elif key == "phase":
                self._set(c, "phase", self._phase_to(value))
            elif key == "duty":
                self._set(c, "pulse_duty" if shape == "pulse" else "duty", fmt(value))
            elif key == "arb":
                self._select_arb(c, value)
            elif key == "frequency" and shape == "arb" and self._has("arb_frequency"):
                self._set(c, "arb_frequency", fmt(value))
            else:
                self._set(c, key, fmt(value))
        self._sync()

    def _select_arb(self, c: int, name: str) -> None:
        raise InstrumentError(f"{self.driver_name}: selecting a stored arbitrary waveform is not written yet; "
                              "use scpi_write")

    def _write_output(self, c: int, on: bool) -> None:
        self._set(c, "output", "ON" if on else "OFF")
        self._sync()

    def _read_system(self) -> dict:
        if not self._has("reference?"):
            return {}
        w = self._query(self.CMD["reference?"]).strip().upper()
        return {"reference": "external" if w.startswith("EXT") else "internal" if w.startswith("INT") else w.lower()}

    # ------------------------------------------------------------ vendor commands
    @expose
    def get_errors(self) -> list[str]:
        """The instrument's error queue, read and cleared: ['-222,"Data out of range"', ...]."""
        return self._errors()

    @expose
    def reset(self) -> None:
        """*RST: factory defaults on every channel, outputs off; then *CLS."""
        self._write("*RST")
        self._sync()
        self._write("*CLS")

    @expose
    def set_reference(self, source: str) -> dict:
        """The 10 MHz reference: 'internal' or 'external'.  Affects every channel."""
        if not self._has("reference"):
            raise InstrumentError(f"{self.driver_name}: the reference command is not known for this make")
        w = str(source).strip().upper()
        self._write(self.CMD["reference"].format(v="EXT" if w.startswith("EXT") else "INT"))
        self._sync()
        return self._read_system()


# ==================================================================================== Keysight
class Keysight33500(ScpiGenerator):
    """Keysight / Agilent 33500B and 33600A (Trueform), one or two channels."""

    driver_name = "Keysight 33500B/33600A"
    makers = ("KEYSIGHT", "AGILENT")
    TO_SHAPE = {**ScpiGenerator.TO_SHAPE}
    CMD = {**ScpiGenerator.CMD,
           "arb_frequency": "{s}FUNC:ARB:FREQ {v}", "arb_frequency?": "{s}FUNC:ARB:FREQ?",
           "arb_rate": "{s}FUNC:ARB:SRAT {v}", "arb_rate?": "{s}FUNC:ARB:SRAT?",
           "arb_name": "{s}FUNC:ARB {v}", "arb_name?": "{s}FUNC:ARB?",
           "reference": "ROSC:SOUR {v}", "reference?": "ROSC:SOUR?"}
    shapes = ("sine", "square", "ramp", "pulse", "noise", "dc", "arb", "prbs")
    # Odd last digit: one channel; even: two (33509B/11B/19B/21B, 33611A/21A have one).
    MODEL_CHANNELS = {"33509B": 1, "33511B": 1, "33519B": 1, "33521B": 1, "33611A": 1, "33621A": 1,
                      "33510B": 2, "33512B": 2, "33520B": 2, "33522B": 2, "33612A": 2, "33622A": 2}
    arb_points = (8, 65536)
    arb_codes = (-32767, 32767)

    def _shape_from(self, word: str) -> tuple[str, dict]:
        if word.strip().upper() == "TRI":                 # its own triangle: a ramp at 50 %
            return "ramp", {"symmetry": 50.0}
        return super()._shape_from(word)

    def _read_extra(self, c: int, ch: dict) -> None:
        if ch["shape"] == "arb":
            ch["frequency"] = parse_number(self._get(c, "arb_frequency"))
            ch["sample_rate"] = parse_number(self._get(c, "arb_rate"))
            ch["arb"] = self._get(c, "arb_name")

    def _select_arb(self, c: int, name: str) -> None:
        self._set(c, "arb_name", f'"{name}"')

    def _upload_arb(self, c: int, norm: np.ndarray, name: str) -> None:
        """DATA:ARB:DAC into volatile memory, as little-endian int16 in an IEEE block, then select it."""
        name = "".join(ch for ch in name.upper() if ch.isalnum() or ch == "_")[:12] or "INSTHUB"
        s = self._prefixes(c)["s"]
        data = self.to_codes(norm).astype("<i2").tobytes()
        block = f"#{len(str(len(data)))}{len(data)}".encode()
        self._write(f"{s}FUNC SIN")                       # the waveform playing cannot be cleared
        self._write(f"{s}DATA:VOL:CLE")
        self._write("FORM:BORD SWAP")
        self._write_raw(f"{s}DATA:ARB:DAC {name},".encode() + block + data + b"\n")
        self._sync()
        self._select_arb(c, name)
        self._write(f"{s}FUNC ARB")
        self._sync()
        errors = self._errors()
        if errors:
            raise InstrumentError(f"uploading {name!r}: {'; '.join(errors)}")

    def _set_arb_rate(self, c: int, sample_rate: float | None) -> bool:
        if sample_rate is not None:
            self._set(c, "arb_rate", fmt(sample_rate))
            self._sync()
        return True


class Keysight33200(ScpiGenerator):
    """Agilent / Keysight 33210A, 33220A (and 33250A): one channel, no channel suffix, USER for
    the arbitrary waveform, one transition time for both pulse edges."""

    driver_name = "Keysight 33210A/33220A/33250A"
    makers = ("KEYSIGHT", "AGILENT")
    suffixes = False
    n_channels = 1
    TO_SHAPE = {**ScpiGenerator.TO_SHAPE, "arb": "USER", "prbs": None}
    FROM_SHAPE = {"USER": "arb"}
    CMD = {**ScpiGenerator.CMD, "rise": "FUNC:PULS:TRAN {v}", "rise?": "FUNC:PULS:TRAN?", "fall": None,
           "fall?": None}
    shape_keys = {**ScpiGenerator.shape_keys, "pulse": (*_WAVE, "width", "duty", "rise")}

    def dialect(self) -> None:
        if self.model.upper().startswith("33250"):        # pulse settings without FUNC:, no pulse duty
            self.CMD = {**self.CMD, "width": "PULS:WIDT {v}", "width?": "PULS:WIDT?", "rise": "PULS:TRAN {v}",
                        "rise?": "PULS:TRAN?", "pulse_duty": None, "pulse_duty?": None}


# ==================================================================================== Rigol
class RigolDG(ScpiGenerator):
    """Rigol DG800 / DG900 / DG1000Z / DG2000 / DG4000: the standard tree with Rigol's words
    (USER for the arbitrary waveform, :OUTPut<n>:IMPedance for the load)."""

    driver_name = "Rigol DG"
    makers = ("RIGOL",)
    TO_SHAPE = {**ScpiGenerator.TO_SHAPE, "arb": "USER", "prbs": None}
    FROM_SHAPE = {"USER": "arb", "ARB": "arb", "HARM": "harmonic", "HARMONIC": "harmonic"}
    CMD = {
        "shape": ":{s}FUNC {v}", "shape?": ":{s}FUNC?",
        "frequency": ":{s}FREQ {v}", "frequency?": ":{s}FREQ?",
        "amplitude": ":{s}VOLT {v}", "amplitude?": ":{s}VOLT?",
        "offset": ":{s}VOLT:OFFS {v}", "offset?": ":{s}VOLT:OFFS?",
        "high": ":{s}VOLT:HIGH {v}", "high?": ":{s}VOLT:HIGH?",
        "low": ":{s}VOLT:LOW {v}", "low?": ":{s}VOLT:LOW?",
        "phase": ":{s}PHAS {v}", "phase?": ":{s}PHAS?",
        "duty": ":{s}FUNC:SQU:DCYC {v}", "duty?": ":{s}FUNC:SQU:DCYC?",
        "pulse_duty": ":{s}PULS:DCYC {v}", "pulse_duty?": ":{s}PULS:DCYC?",
        "symmetry": ":{s}FUNC:RAMP:SYMM {v}", "symmetry?": ":{s}FUNC:RAMP:SYMM?",
        "width": ":{s}PULS:WIDT {v}", "width?": ":{s}PULS:WIDT?",
        "rise": ":{s}PULS:TRAN:LEAD {v}", "rise?": ":{s}PULS:TRAN:LEAD?",
        "fall": ":{s}PULS:TRAN:TRA {v}", "fall?": ":{s}PULS:TRAN:TRA?",
        "delay": ":{s}PULS:DEL {v}", "delay?": ":{s}PULS:DEL?",
        "output": ":{o} {v}", "output?": ":{o}?",
        "load": ":{o}:IMP {v}", "load?": ":{o}:IMP?",
        "polarity": ":{o}:POL {v}", "polarity?": ":{o}:POL?",
        "volt_unit": ":{s}VOLT:UNIT VPP",
        "reference": None, "reference?": None,
        "error?": ":SYST:ERR?",
        "opc?": "*OPC?",
    }
    shape_keys = {**ScpiGenerator.shape_keys, "pulse": (*_WAVE, "width", "duty", "rise", "fall", "delay")}
    MODEL_CHANNELS = {"DG811": 1, "DG821": 1, "DG831": 1, "DG812": 2, "DG822": 2, "DG832": 2, "DG9": 2,
                      "DG10": 2, "DG20": 2, "DG40": 2, "DG50": 2}


# ==================================================================================== Tektronix
class TektronixAFG(ScpiGenerator):
    """Tektronix AFG1000 / AFG3000 / AFG31000: the tree with Tektronix's words (PRNoise, EMEMory,
    OUTPut<n>:IMPedance, phases in radians unless a unit is given)."""

    driver_name = "Tektronix AFG"
    makers = ("TEKTRONIX",)
    TO_SHAPE = {**ScpiGenerator.TO_SHAPE, "noise": "PRN", "arb": "EMEM", "prbs": None}
    FROM_SHAPE = {"PRN": "noise", "PRNOISE": "noise", "EMEM": "arb", "EMEMORY": "arb", "EMEM1": "arb",
                  "EMEM2": "arb", "USER": "arb", "USER1": "arb", "USER2": "arb", "USER3": "arb", "USER4": "arb",
                  "EFIL": "arb", "EFILE": "arb", "HAV": "haversine", "HAVERSINE": "haversine"}
    CMD = {**ScpiGenerator.CMD,
           "duty": None, "duty?": None,                   # a square is 50 %: use a pulse for other duties
           "pulse_duty": "{s}PULS:DCYC {v}", "pulse_duty?": "{s}PULS:DCYC?",
           "width": "{s}PULS:WIDT {v}", "width?": "{s}PULS:WIDT?",
           "rise": "{s}PULS:TRAN:LEAD {v}", "rise?": "{s}PULS:TRAN:LEAD?",
           "fall": "{s}PULS:TRAN:TRA {v}", "fall?": "{s}PULS:TRAN:TRA?",
           "delay": "{s}PULS:DEL {v}", "delay?": "{s}PULS:DEL?",
           "output": "{o}:STAT {v}", "output?": "{o}:STAT?",
           "load": "{o}:IMP {v}", "load?": "{o}:IMP?"}
    shape_keys = {**ScpiGenerator.shape_keys, "square": (*_WAVE, "phase"),
                  "pulse": (*_WAVE, "width", "duty", "rise", "fall", "delay")}
    MODEL_CHANNELS = {"AFG1022": 2, "AFG1062": 2, "AFG3011": 1, "AFG3021": 1, "AFG3101": 1, "AFG3251": 1,
                      "AFG3022": 2, "AFG3102": 2, "AFG3252": 2, "AFG31021": 1, "AFG31051": 1, "AFG31101": 1,
                      "AFG31151": 1, "AFG31251": 1, "AFG31022": 2, "AFG31052": 2, "AFG31102": 2, "AFG31152": 2,
                      "AFG31252": 2}

    def dialect(self) -> None:
        if self.model.upper().startswith("AFG10"):        # AFG1000: Vpp only, no high/low, polarity, *OPC
            self._without("high", "low", "polarity", "opc", "volt_unit")
            self.shape_keys = {k: tuple(x for x in v if x not in ("high", "low")) for k, v in self.shape_keys.items()}

    def _phase_from(self, text: str) -> float:
        return float(np.degrees(parse_number(text)))      # the query answers in radians

    def _phase_to(self, degrees: float) -> str:
        return f"{fmt(degrees)}DEG"
