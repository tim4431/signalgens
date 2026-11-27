"""An emulated Keysight 33500B-series generator (33522B, two channels), speaking standard SCPI.

Written from the Trueform Operating and Service Guide (33500-90901), not recorded from an
instrument: replies as the guide gives them ('+1.000000000000000E+03', OUTP? '1', a high-Z load
'+9.900000000000000E+37', SYST:ERR? '+0,"No error"'), and what the guide says it does:
  * an amplitude and offset that do not fit together (|offset| + amplitude/2 > 5 V into 50 ohm)
    adjust the other value and leave -221 "Settings conflict" in the error queue;
  * a value out of range is clamped with -222 "Data out of range";
  * the load setting rescales the displayed levels (the output stays);
  * an unknown command leaves -113 "Undefined header" and no reply.
Only the short forms of the mnemonics are understood (the driver sends those).
"""
from __future__ import annotations

import re
import threading

import numpy as np

LEVEL_LIMIT = 10.0      # V open circuit (5 V into 50 ohm)
MAX_FREQ = {"SIN": 30e6, "SQU": 30e6, "RAMP": 200e3, "TRI": 200e3, "PULS": 30e6, "PRBS": 30e6, "ARB": 30e6}


class _Undefined(Exception):
    pass


def _nr3(v: float) -> str:
    return f"{v:+.15E}"


class KeysightEmulator:
    def __init__(self, model: str = "33522B", serial: str = "MY00000000", firmware: str = "sim"):
        self.model = model
        self.n = 1 if model in ("33509B", "33511B", "33519B", "33521B", "33611A", "33621A") else 2
        self.idn = f"Keysight Technologies,{model},{serial},{firmware}"
        self.lock = threading.Lock()
        self.unplugged = False
        self.sent: list[str] = []
        self.reset()

    def reset(self) -> None:
        self.ch = {c: {"FUNC": "SIN", "FREQ": 1000.0, "AMP": 0.2, "OFFS": 0.0, "PHAS": 0.0, "DCYC": 50.0,
                       "PDCYC": 10.0, "SYMM": 100.0, "WIDT": 1e-4, "LEAD": 1e-8, "TRA": 1e-8, "ARB": "",
                       "SRAT": 4e4, "OUTP": False, "LOAD": 50.0, "POL": "NORM", "UNIT": "VPP"}
                   for c in range(1, self.n + 1)}
        self.volatile: dict[int, dict[str, np.ndarray]] = {c: {} for c in range(1, self.n + 1)}
        self.errors: list[str] = []
        self.border = "NORM"
        self.rosc = "INT"

    @staticmethod
    def is_binary(data: bytes) -> bool:
        return b"DATA:ARB:DAC" in data[:24]

    def handle(self, message: bytes):
        with self.lock:
            if self.is_binary(message):
                self._upload(message)
                return None
            text = message.decode("latin-1").strip()
            self.sent.append(text)
            try:
                return self._command(text)
            except _Undefined:
                self.errors.append(f'-113,"Undefined header;{text}"')
                return None

    # --- levels ------------------------------------------------------------------------
    def _gain(self, c: int) -> float:
        load = self.ch[c]["LOAD"]
        return 1.0 if load >= 9.9e37 else load / (load + 50.0)

    def _fit(self, c: int, changed: str) -> None:
        """Keep |offset| + amplitude/2 within the limit, adjusting the value NOT just set."""
        w = self.ch[c]
        if w["AMP"] > 2 * LEVEL_LIMIT:
            w["AMP"] = 2 * LEVEL_LIMIT
            self.errors.append('-222,"Data out of range"')
        if abs(w["OFFS"]) + w["AMP"] / 2 > LEVEL_LIMIT + 1e-12:
            if changed == "AMP":
                w["OFFS"] = np.sign(w["OFFS"]) * (LEVEL_LIMIT - w["AMP"] / 2)
            else:
                w["AMP"] = 2 * (LEVEL_LIMIT - abs(w["OFFS"]))
            self.errors.append('-221,"Settings conflict;amplitude and offset"')

    # --- parsing -----------------------------------------------------------------------
    def _command(self, text: str):
        head, _, arg = text.partition(" ")
        head = head.lstrip(":").upper()
        q = head.endswith("?")
        head = head.rstrip("?")
        arg = arg.strip()
        if head in ("*IDN", "*OPC", "*RST", "*CLS", "SYST:ERR", "FORM:BORD", "ROSC:SOUR"):
            return self._system(head, arg, q)
        m = re.fullmatch(r"(?:SOUR(\d))?:?(.*)", head) if head.startswith("SOUR") else None
        if m:
            c, rest = int(m.group(1) or 1), m.group(2)
            return self._source(c, rest, arg, q)
        m = re.fullmatch(r"OUTP(\d)?(?::(.*))?", head)
        if m:
            return self._output(int(m.group(1) or 1), m.group(2) or "", arg, q)
        raise _Undefined

    def _system(self, head, arg, q):
        if head == "*IDN" and q:
            return self.idn
        if head == "*OPC" and q:
            return "1"
        if head == "*RST":
            self.reset()
            return None
        if head == "*CLS":
            self.errors.clear()
            return None
        if head == "SYST:ERR" and q:
            return self.errors.pop(0) if self.errors else '+0,"No error"'
        if head == "FORM:BORD":
            if q:
                return self.border
            self.border = "SWAP" if arg.upper().startswith("SWAP") else "NORM"
            return None
        if head == "ROSC:SOUR":
            if q:
                return self.rosc
            self.rosc = "EXT" if arg.upper().startswith("EXT") else "INT"
            return None
        raise _Undefined

    _KEYS = {"FREQ": "FREQ", "VOLT": "AMP", "VOLT:OFFS": "OFFS", "PHAS": "PHAS", "FUNC:SQU:DCYC": "DCYC",
             "FUNC:PULS:DCYC": "PDCYC", "FUNC:RAMP:SYMM": "SYMM", "FUNC:PULS:WIDT": "WIDT",
             "FUNC:PULS:TRAN:LEAD": "LEAD", "FUNC:PULS:TRAN:TRA": "TRA", "FUNC:ARB:SRAT": "SRAT"}

    def _source(self, c: int, rest: str, arg: str, q: bool):
        if c not in self.ch:
            raise _Undefined
        w, g = self.ch[c], self._gain(c)
        if rest == "FUNC":
            if q:
                return w["FUNC"]
            word = arg.upper()
            if word not in ("SIN", "SQU", "TRI", "RAMP", "PULS", "PRBS", "NOIS", "ARB", "DC"):
                self.errors.append('-224,"Illegal parameter value"')
                return None
            w["FUNC"] = word
            if w["FREQ"] > MAX_FREQ.get(word, 30e6):
                w["FREQ"] = MAX_FREQ[word]
                self.errors.append('-221,"Settings conflict;frequency reduced"')
            return None
        if rest == "FUNC:ARB":
            if q:
                return f'"{w["ARB"]}"'
            name = arg.strip('"').upper()
            if name not in self.volatile[c]:
                self.errors.append('-224,"Illegal parameter value;no such waveform"')
                return None
            w["ARB"] = name
            return None
        if rest == "FUNC:ARB:FREQ":
            n = len(self.volatile[c].get(w["ARB"], np.zeros(8)))
            if q:
                return _nr3(w["SRAT"] / n)
            w["SRAT"] = float(arg) * n
            return None
        if rest == "DATA:VOL:CLE":
            if w["FUNC"] == "ARB":
                self.errors.append('-221,"Settings conflict;cannot clear the waveform in use"')
                return None
            self.volatile[c].clear()
            w["ARB"] = ""
            return None
        if rest == "VOLT:UNIT":
            if q:
                return w["UNIT"]
            w["UNIT"] = arg.upper()
            return None
        if rest in ("VOLT:HIGH", "VOLT:LOW"):
            hi, lo = w["OFFS"] + w["AMP"] / 2, w["OFFS"] - w["AMP"] / 2
            if q:
                return _nr3((hi if rest == "VOLT:HIGH" else lo) * g)
            v = float(arg) / g
            hi, lo = (v, lo) if rest == "VOLT:HIGH" else (hi, v)
            if hi < lo:
                self.errors.append('-221,"Settings conflict;high below low"')
                return None
            w["AMP"], w["OFFS"] = hi - lo, (hi + lo) / 2
            self._fit(c, "AMP")
            return None
        key = self._KEYS.get(rest)
        if key is None:
            raise _Undefined
        if q:
            v = w[key] * (g if key in ("AMP", "OFFS") else 1)
            return _nr3(v)
        try:
            v = float(arg)
        except ValueError:
            self.errors.append('-104,"Data type error"')
            return None
        if key in ("AMP", "OFFS"):
            w[key] = v / g
            self._fit(c, key)
        elif key == "FREQ":
            top = MAX_FREQ.get(w["FUNC"], 30e6)
            if v > top:
                v = top
                self.errors.append('-222,"Data out of range"')
            w["FREQ"] = v
        else:
            w[key] = v
        return None

    def _output(self, c: int, rest: str, arg: str, q: bool):
        if c not in self.ch:
            raise _Undefined
        w = self.ch[c]
        if rest == "":
            if q:
                return "1" if w["OUTP"] else "0"
            w["OUTP"] = arg.upper() in ("ON", "1")
            return None
        if rest == "LOAD":
            if q:
                return _nr3(9.9e37 if w["LOAD"] >= 9.9e37 else w["LOAD"])
            w["LOAD"] = 9.9e37 if arg.upper().startswith("INF") else min(max(float(arg), 1.0), 10000.0)
            return None
        if rest == "POL":
            if q:
                return w["POL"]
            w["POL"] = "INV" if arg.upper().startswith("INV") else "NORM"
            return None
        raise _Undefined

    def _upload(self, message: bytes) -> None:
        m = re.match(rb"SOUR(\d):DATA:ARB:DAC ([A-Z0-9_]+),#(\d)", message)
        if not m:
            self.errors.append('-113,"Undefined header"')
            return
        c, name, nd = int(m.group(1)), m.group(2).decode(), int(m.group(3))
        start = m.end()
        n = int(message[start:start + nd])
        data = message[start + nd:start + nd + n]
        self.sent.append(f"SOUR{c}:DATA:ARB:DAC {name},<{n} bytes>")
        self.volatile[c][name] = np.frombuffer(data, dtype="<i2" if self.border == "SWAP" else ">i2").copy()
