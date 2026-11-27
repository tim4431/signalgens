"""An emulated Siglent SDG (X series), speaking its command set in-process.

Its replies are the ones recorded from an SDG2042X (firmware 2.01.01.38R4) on 2026-11-26: every
query's header echo, units glued to numbers ('1000HZ', '8.4e-09S', a pulse's 'WIDTH,0.0002'
without), and what it does that the guide does not say:
  * values out of range are clamped, with no error; unknown parameters, and shapes the series
    lacks (PRBS, IQ on an SDG2000X), are ignored, also with no error;
  * an unknown command gets no reply, and SYST:ERR? then says -113 "Undefined header";
  * the load setting rescales every displayed level by R/(R + 50) (the output stays): levels
    are kept as open-circuit voltages and shown for the load;
  * any BSWV WVTP (even the shape it has) ends a modulation, sweep or burst;
  * MDWV / SWWV / BTWV parameters sent while their STATE is OFF are dropped;
  * a setting that arrives while the one before is still being carried out is dropped, with no
    error (a query in between waits for it): here, a setting right after a setting, with no query
    between, is dropped and counted in `dropped` (stricter than the SDG, which loses some);
  * selecting a user waveform that does not exist is ignored, with no error;
  * WVDT? leaves a spurious -108 "Parameter not allowed" in the error queue.
The rounding and limits beyond those (minimum amplitude, arb frequency) are plausible, not
measured.
"""
from __future__ import annotations

import math
import struct
import threading

from ..drivers.siglent_sdg import MOD_TYPES, model_spec, pairs, parse_model, series_of

#: Some of the SDG2042X's built-in waveforms (STL? lists 196 of them, sorted as text).
BUILTINS = {2: "StairUp", 3: "StairDn", 4: "StairUD", 5: "Ppulse", 6: "Npulse", 7: "Trapezia", 8: "Upramp",
            9: "Dnramp", 10: "ExpFal", 11: "ExpRise", 18: "Sinc", 19: "Gaussian", 36: "Triangle", 47: "Square"}
BUILTIN_POINTS = 16384
LEVEL_LIMIT = 10.0          # V, open circuit: |offset| + amplitude/2
MIN_AMPLITUDE = 0.002       # Vpp, open circuit

#: Commands without a channel prefix, and those whose reply has no header.
_GLOBAL = {"*IDN", "*OPC", "*RST", "ROSC", "MODE", "EQPHASE", "PACP", "STL", "WVDT", "SCDP", "VOLTPRT", "SYST:ERR"}
_BARE = {"*IDN", "*OPC", "VOLTPRT", "SYST:ERR", "SCDP"}
#: Units the SDG glues to each parameter, per command.
_UNITS = {
    "SWWV": {"TIME": "S", "START": "HZ", "STOP": "HZ", "MARK_FREQ": "HZ"},
    "BTWV": {"PRD": "S", "DLAY": "S"},
    "MDWV": {"FRQ": "HZ", "KFRQ": "HZ", "HFRQ": "HZ"},
}


def _g(v: float) -> str:
    """A number as the SDG writes it: '1000', '0.001', '8.4e-09', '1234.567891'."""
    return "0" if v == 0 else f"{v:.10g}"


def _gain(load) -> float:
    return 1.0 if load == "HZ" else float(load) / (float(load) + 50.0)


class _Undefined(Exception):
    """A command the SDG does not know: no reply, and -113 in the error queue."""


class SDGEmulator:
    """The instrument's state and its command parser.  Survives reconnects, like a real one."""

    def __init__(self, model: str = "SDG2042X", serial: str = "SIM0000001", firmware: str = "sim"):
        self.model = parse_model(model) or model
        self.series = series_of(self.model)
        if self.series is None or self.series.legacy:
            raise ValueError(f"the emulator speaks the X-series commands; {model!r} is not one")
        self.idn = f"Siglent Technologies,{self.model},{serial},{firmware}"
        self.spec = model_spec(self.model).get("max_frequency") or {"sine": 40e6, "square": 25e6, "pulse": 25e6,
                                                                     "ramp": 1e6}
        self.lock = threading.Lock()
        self.unplugged = False
        self.sent: list[str] = []
        self.dropped: list[str] = []              # settings that came while the one before was carried out
        self._busy = False                        # a setting was received and no query has come since
        self.user: dict[str, bytes] = {}          # user waveforms survive *RST
        self.reset()

    def reset(self) -> None:
        n = self.series.channels
        chans = range(1, n + 1)
        self.ch = {c: {"WVTP": "SINE", "FRQ": 1000.0, "AMP": 4.0, "OFST": 0.0, "PHSE": 0.0, "DUTY": 50.0,
                       "PDUTY": 20.0, "SYM": 50.0, "RISE": 8.4e-9, "FALL": 8.4e-9, "DLY": 0.0, "STDEV": 0.52,
                       "MEAN": 0.0} for c in chans}
        self.out = {c: {"STATE": False, "LOAD": "HZ", "PLRT": "NOR"} for c in chans}
        self.md = {c: {"STATE": False, "TYPE": "AM",
                       "AM": {"MDSP": "SINE", "SRC": "INT", "FRQ": 100.0, "DEPTH": 100.0},
                       "DSBAM": {"MDSP": "SINE", "SRC": "INT", "FRQ": 100.0},
                       "FM": {"MDSP": "SINE", "SRC": "INT", "FRQ": 100.0, "DEVI": 100.0},
                       "PM": {"MDSP": "SINE", "SRC": "INT", "FRQ": 100.0, "DEVI": 100.0},
                       "PWM": {"MDSP": "SINE", "SRC": "INT", "FRQ": 100.0, "DEVI": 1e-4},
                       "ASK": {"SRC": "INT", "KFRQ": 100.0},
                       "FSK": {"SRC": "INT", "KFRQ": 100.0, "HFRQ": 2000.0},
                       "PSK": {"SRC": "INT", "KFRQ": 100.0, "PLRT": "POS"}} for c in chans}
        self.sw = {c: {"STATE": False, "TIME": 1.0, "STOP": 1500.0, "START": 500.0, "TRSR": "INT", "TRMD": "OFF",
                       "SWMD": "LINE", "DIR": "UP", "SYM": 0.0, "MARK_STATE": "OFF", "MARK_FREQ": 0.0,
                       "IDLE_FREQ": "START_FREQ"} for c in chans}
        self.bt = {c: {"STATE": False, "PRD": 0.01, "STPS": 0.0, "TRSR": "INT", "TRMD": "OFF", "TIME": 1.0,
                       "DLAY": 6.76e-7, "GATE_NCYC": "NCYC", "PLRT": "POS"} for c in chans}
        self.arb = {c: ("builtin", 2) for c in chans}
        self.srate = {c: {"MODE": "DDS", "VALUE": 1e6} for c in chans}
        self.sync = {c: {"STATE": False, "TYPE": f"CH{c}"} for c in chans}
        self.rosc, self.ref_out, self.phase_mode = "INT", False, "PHASE-LOCKED"
        self.errors: list[str] = []
        self.triggers = {c: 0 for c in chans}

    # --- the link ----------------------------------------------------------------------
    @staticmethod
    def is_binary(data: bytes) -> bool:
        """A WVDT upload: one message, whatever bytes its data holds."""
        return b"WVDT " in data[:12] and b"WAVEDATA," in data

    def handle(self, message: bytes):
        with self.lock:
            if self.is_binary(message):
                self._upload(message)
                self._busy = True
                return None
            text = message.decode("latin-1").strip()
            self.sent.append(text)
            is_query = "?" in text.split(" ", 1)[0]
            if not is_query:
                if self._busy:
                    self.dropped.append(text)     # still carrying out the setting before: lost
                    return None
                self._busy = True
            else:
                self._busy = False                # a query waits until the settings before it are done
            try:
                return self._command(text)
            except _Undefined:
                self.errors.append(f'-113,"Undefined header;{text}"')
                return None

    def _command(self, text: str):
        head, _, arg = text.partition(" ")
        query = head.endswith("?")
        head = head.rstrip("?").upper()
        c = None
        if head.startswith("C") and ":" in head and head[1:head.index(":")].isdigit():
            c = int(head[1:head.index(":")])
            head = head[head.index(":") + 1:]
            if c not in self.ch:
                raise _Undefined
        if (c is None) != (head in _GLOBAL):
            raise _Undefined
        fn = getattr(self, "_" + head.lower().replace("*", "star_").replace(":", "_"), None)
        if fn is None:
            raise _Undefined
        reply = fn(c, arg.strip(), query)
        if not query:
            return None
        prefix = b"" if head in _BARE else f"{f'C{c}:' if c else ''}{head} ".encode()
        if isinstance(reply, bytes):
            return prefix + reply + b"\n"
        return prefix.decode() + reply

    @staticmethod
    def _tokens(arg: str) -> list[str]:
        return [t.strip() for t in arg.split(",")] if arg else []

    @staticmethod
    def _num(text: str) -> float:
        return float(str(text).upper().replace("SA/S", "").rstrip("HZSV"))

    # --- levels (kept open circuit, shown for the load) --------------------------------
    def _max_freq(self, c: int) -> float:
        shape = self.ch[c]["WVTP"].lower()
        return self.spec.get(shape, self.spec["sine"])

    @staticmethod
    def _clamp_levels(w: dict) -> None:
        w["AMP"] = min(max(w["AMP"], MIN_AMPLITUDE), 2 * LEVEL_LIMIT)
        room = LEVEL_LIMIT - w["AMP"] / 2
        w["OFST"] = min(max(w["OFST"], -room), room)

    # --- system ------------------------------------------------------------------------
    def _star_idn(self, c, arg, q):
        return self.idn

    def _star_opc(self, c, arg, q):
        return "1"

    def _star_rst(self, c, arg, q):
        self.reset()

    def _syst_err(self, c, arg, q):
        if not q:
            raise _Undefined
        return self.errors.pop(0) if self.errors else '0,"No error"'

    def _voltprt(self, c, arg, q):
        return "ON"

    def _rosc(self, c, arg, q):
        if q:
            return f"{self.rosc},10MOUT,{'ON' if self.ref_out else 'OFF'}"
        t = [x.upper() for x in self._tokens(arg)]
        if t and t[0] in ("INT", "EXT"):
            self.rosc = t[0]
        if len(t) >= 2 and t[0] == "10MOUT":
            self.ref_out = t[1] == "ON"

    def _mode(self, c, arg, q):
        if q:
            return self.phase_mode
        self.phase_mode = "INDEPENDENT" if arg.upper().startswith("IND") else "PHASE-LOCKED"

    def _eqphase(self, c, arg, q):
        return None

    def _pacp(self, c, arg, q):
        t = [x.upper() for x in self._tokens(arg)]
        if len(t) != 2 or not all(x[:1] == "C" and x[1:].isdigit() and int(x[1:]) in self.ch for x in t):
            raise _Undefined
        dst, src = int(t[0][1:]), int(t[1][1:])
        self.ch[dst] = dict(self.ch[src])
        self.out[dst] = {**self.out[src], "STATE": self.out[dst]["STATE"]}   # the output stays as it was
        self.arb[dst] = self.arb[src]

    def _scdp(self, c, arg, q):
        size = 54 + 16
        return b"BM" + struct.pack("<I", size) + bytes(size - 6)

    # --- basic wave --------------------------------------------------------------------
    def _bswv(self, c, arg, q):
        if q:
            return self._bswv_reply(c)
        w, g = self.ch[c], _gain(self.out[c]["LOAD"])
        t = self._tokens(arg)
        for k, v in zip(t[0::2], t[1::2]):
            k = k.upper()
            try:
                if k == "WVTP":
                    shape = v.upper()
                    if shape.lower() in self.series.shapes:      # PRBS, IQ on an SDG2000X: ignored
                        w["WVTP"] = shape
                        self.md[c]["STATE"] = self.sw[c]["STATE"] = self.bt[c]["STATE"] = False
                        if shape != "ARB":
                            self.arb[c] = ("builtin", 2)        # leaving ARB forgets the selection
                elif k in ("FRQ", "PERI"):
                    f = self._num(v) if k == "FRQ" else 1 / self._num(v)
                    w["FRQ"] = min(max(f, 1e-6), self._max_freq(c))
                elif k in ("AMP", "OFST"):
                    w[k] = self._num(v) / g
                    self._clamp_levels(w)
                elif k in ("HLEV", "LLEV"):
                    hi, lo = w["OFST"] + w["AMP"] / 2, w["OFST"] - w["AMP"] / 2
                    hi, lo = (self._num(v) / g, lo) if k == "HLEV" else (hi, self._num(v) / g)
                    w["AMP"], w["OFST"] = max(hi - lo, MIN_AMPLITUDE), (hi + lo) / 2
                    self._clamp_levels(w)
                elif k == "PHSE":
                    w["PHSE"] = self._num(v) % 360
                elif k == "DUTY":
                    w["PDUTY" if w["WVTP"] == "PULSE" else "DUTY"] = min(max(self._num(v), 0.1), 99.9)
                elif k == "WIDTH":
                    w["PDUTY"] = min(max(self._num(v) * w["FRQ"] * 100, 0.1), 99.9)
                elif k == "SYM":
                    w["SYM"] = min(max(self._num(v), 0.0), 100.0)
                elif k in ("RISE", "FALL"):
                    w[k] = max(self._num(v), 8.4e-9)
                elif k == "DLY":
                    w["DLY"] = self._num(v)
                elif k == "STDEV":
                    w["STDEV"] = max(self._num(v), 1e-4) / g
                elif k == "MEAN":
                    w["MEAN"] = self._num(v) / g
                # anything else (BOGUS, MAX_OUTPUT_AMP, ...) is ignored, as the SDG does
            except (ValueError, ZeroDivisionError):
                pass

    def _arb_points(self, c: int) -> int:
        kind, what = self.arb[c]
        return BUILTIN_POINTS if kind == "builtin" else len(self.user[what]) // 2

    def _bswv_reply(self, c: int) -> str:
        w, load = self.ch[c], self.out[c]["LOAD"]
        g = _gain(load)
        shape = w["WVTP"]
        amp, off = w["AMP"] * g, w["OFST"] * g
        freq = self.srate[c]["VALUE"] / self._arb_points(c) if (shape == "ARB" and self.srate[c]["MODE"] == "TARB") \
            else w["FRQ"]
        if shape == "NOISE":
            return f"WVTP,NOISE,MAX_OUTPUT_AMP,20V,STDEV,{_g(w['STDEV'] * g)}V,MEAN,{_g(w['MEAN'] * g)}V,BANDSTATE,OFF"
        if shape == "DC":
            return f"WVTP,DC,MAX_OUTPUT_AMP,20V,OFST,{_g(off)}V"
        vrms = amp / {"SINE": 2 * math.sqrt(2), "RAMP": 2 * math.sqrt(3)}.get(shape, 2.0)
        dbm = 0.0 if load == "HZ" else 10 * math.log10(vrms ** 2 / float(load) / 1e-3)
        head = f"WVTP,{shape},FRQ,{_g(freq)}HZ,PERI,{_g(1 / freq)}S,AMP,{_g(amp)}V,"
        rms = "" if shape == "ARB" else f"AMPVRMS,{_g(vrms)}Vrms,AMPDBM,{_g(dbm)}dBm,"
        lev = f"MAX_OUTPUT_AMP,20V,OFST,{_g(off)}V,HLEV,{_g(off + amp / 2)}V,LLEV,{_g(off - amp / 2)}V"
        if shape == "PULSE":
            return (f"{head}{rms}{lev},DUTY,{_g(w['PDUTY'])},WIDTH,{_g(w['PDUTY'] / 100 / freq)},"
                    f"RISE,{_g(w['RISE'])}S,FALL,{_g(w['FALL'])}S,DLY,{_g(w['DLY'])}")
        tail = {"SQUARE": f",DUTY,{_g(w['DUTY'])}", "RAMP": f",SYM,{_g(w['SYM'])}"}.get(shape, "")
        return f"{head}{rms}{lev},PHSE,{_g(w['PHSE'])}{tail}"

    def _carrier(self, c: int) -> str:
        """The CARR section of MDWV? / SWWV? / BTWV?: the basic wave without PERI, the limit and levels."""
        p = pairs(self._bswv_reply(c))
        return ",".join(f"{k},{v}" for k, v in p.items() if k not in ("PERI", "MAX_OUTPUT_AMP", "HLEV", "LLEV"))

    # --- output ------------------------------------------------------------------------
    def _outp(self, c, arg, q):
        o = self.out[c]
        if q:
            return f"{'ON' if o['STATE'] else 'OFF'},LOAD,{o['LOAD']},POWERON_STATE,0,PLRT,{o['PLRT']}"
        t = self._tokens(arg)
        i = 0
        while i < len(t):
            k = t[i].upper()
            if k in ("ON", "OFF"):
                o["STATE"] = k == "ON"
                i += 1
                continue
            v = t[i + 1].upper() if i + 1 < len(t) else ""
            if k == "LOAD":
                if v in ("HZ", "HIGHZ"):
                    o["LOAD"] = "HZ"
                else:
                    try:
                        o["LOAD"] = str(int(min(max(float(v), 50), 100000)))
                    except ValueError:
                        pass
            elif k == "PLRT":
                o["PLRT"] = "INVT" if v.startswith("INV") else "NOR"
            i += 2

    # --- modulation, sweep, burst --------------------------------------------------------
    def _set_params(self, store: dict, arg: str, kinds=()) -> None:
        """MDWV / SWWV / BTWV pairs.  STATE first; the rest is dropped while the state is OFF."""
        t = self._tokens(arg)
        kind, i = None, 0
        while i < len(t):
            k = t[i].upper()
            if k in kinds:
                kind = k
                if store["STATE"]:
                    store["TYPE"] = k
                i += 1
                continue
            if i + 1 >= len(t):
                break
            v = t[i + 1]
            if k == "STATE":
                store["STATE"] = v.upper() == "ON"
            elif store["STATE"]:
                target = store[kind] if kind else store
                if k in target:                       # unknown parameters are ignored
                    if isinstance(target[k], str):
                        target[k] = v.upper()
                    else:
                        try:
                            target[k] = self._num(v)
                        except ValueError:
                            target[k] = v.upper()
            i += 2

    @staticmethod
    def _value(cmd: str, key: str, value, kind: str | None = None) -> str:
        if isinstance(value, str):
            return value
        if cmd == "BTWV" and key == "TIME" and float(value).is_integer():
            return str(int(value))
        if cmd == "MDWV" and key == "DEVI":
            return f"{_g(value)}{'HZ' if kind == 'FM' else ''}"
        return f"{_g(value)}{_UNITS[cmd].get(key, '')}"

    def _mdwv(self, c, arg, q):
        m = self.md[c]
        if q:
            if not m["STATE"]:
                return "STATE,OFF"
            kind = m["TYPE"]
            p = ",".join(f"{k},{self._value('MDWV', k, v, kind)}" for k, v in m[kind].items())
            return f"STATE,ON,{kind},{p},CARR,{self._carrier(c)}"
        self._set_params(m, arg, MOD_TYPES)
        if m["STATE"]:
            self.sw[c]["STATE"] = self.bt[c]["STATE"] = False

    def _swwv(self, c, arg, q):
        s = self.sw[c]
        if q:
            if not s["STATE"]:
                return "STATE,OFF"
            p = ",".join(f"{k},{self._value('SWWV', k, v)}" for k, v in s.items() if k != "STATE")
            return f"STATE,ON,{p},CARR,{self._carrier(c)}"
        if arg.upper() == "MTRIG":
            self.triggers[c] += 1
            return None
        self._set_params(s, arg)
        if s["STATE"]:
            self.md[c]["STATE"] = self.bt[c]["STATE"] = False

    def _btwv(self, c, arg, q):
        b = self.bt[c]
        if q:
            if not b["STATE"]:
                return "STATE,OFF"
            if b["GATE_NCYC"] == "GATE":
                keys = ("PRD", "STPS", "TRSR", "GATE_NCYC", "PLRT")
            elif b["TRSR"] == "MAN":
                keys = ("STPS", "TRSR", "TRMD", "TIME", "DLAY", "GATE_NCYC")
            else:
                keys = ("PRD", "STPS", "TRSR", "TRMD", "TIME", "DLAY", "GATE_NCYC")
            p = ",".join(f"{k},{self._value('BTWV', k, b[k])}" for k in keys)
            extra = ",COUNTER,1" if b["TRSR"] == "MAN" and b["GATE_NCYC"] == "NCYC" else ""
            return f"STATE,ON,{p}{extra},CARR,{self._carrier(c)}"
        if arg.upper() == "MTRIG":
            self.triggers[c] += 1
            return None
        self._set_params(b, arg)
        if b["STATE"]:
            self.md[c]["STATE"] = self.sw[c]["STATE"] = False

    # --- arbitrary waveforms ---------------------------------------------------------------
    def _arwv(self, c, arg, q):
        if q:
            kind, what = self.arb[c]
            return f"INDEX,{what},NAME,{BUILTINS.get(what, f'M{what}')}" if kind == "builtin" else f"NAME,{what}.bin"
        t = self._tokens(arg)
        if len(t) >= 2 and t[0].upper() == "INDEX" and t[1].isdigit():
            self.arb[c] = ("builtin", int(t[1]))
            self.ch[c]["WVTP"] = "ARB"
        elif len(t) >= 2 and t[0].upper() == "NAME":
            name = t[1].strip('"')
            name = name[:-4] if name.lower().endswith(".bin") else name
            if name in self.user:                     # an unknown name is ignored, without an error
                self.arb[c] = ("user", name)
                self.ch[c]["WVTP"] = "ARB"

    def _srate(self, c, arg, q):
        s = self.srate[c]
        if q:
            return "MODE,DDS" if s["MODE"] == "DDS" else f"MODE,TARB,VALUE,{_g(s['VALUE'])}Sa/s"
        p = pairs(arg)
        if p.get("MODE", "").upper() in ("DDS", "TARB"):
            s["MODE"] = p["MODE"].upper()
            if s["MODE"] == "TARB":
                self.ch[c]["WVTP"] = "ARB"
        if "VALUE" in p:
            s["VALUE"] = min(max(self._num(p["VALUE"]), 1e-6), 75e6)

    def _sync(self, c, arg, q):
        s = self.sync[c]
        if q:
            return f"{'ON' if s['STATE'] else 'OFF'},TYPE,{s['TYPE']}"
        t = [x.upper() for x in self._tokens(arg)]
        if t and t[0] in ("ON", "OFF"):
            s["STATE"] = t[0] == "ON"
        if "TYPE" in t and t.index("TYPE") + 1 < len(t):
            s["TYPE"] = t[t.index("TYPE") + 1]

    def _stl(self, c, arg, q):
        if arg.upper() == "USER":
            return "WVNM" + "".join(f",{n}" for n in self.user)
        return ", ".join(f"M{i}, {n}" for i, n in sorted(BUILTINS.items(), key=lambda kv: str(kv[0])))

    def _wvdt(self, c, arg, q):
        """WVDT? USER,<name>: the header, the data, a newline; and a spurious -108 behind it."""
        t = self._tokens(arg)
        if not q or len(t) < 2 or t[1] not in self.user:
            raise _Undefined
        data = self.user[t[1]]
        self.errors.append('-108,"Parameter not allowed"')
        return f"POS, /Local, WVNM, {t[1]}, LENGTH, {len(data)}B, TYPE, 6, WAVEDATA,".encode("latin-1") + data

    def _upload(self, message: bytes) -> None:
        i = message.index(b"WAVEDATA,")
        head = message[:i].decode("latin-1")
        data = message[i + len(b"WAVEDATA,"):]
        self.sent.append(f"{head}WAVEDATA,<{len(data)} bytes>")
        params = pairs(head.split(" ", 1)[1])
        name = params.get("WVNM", "wave")
        self.user[name] = bytes(data[:len(data) // 2 * 2])
