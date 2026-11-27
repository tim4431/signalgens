"""The standard-SCPI drivers: Keysight against its emulator (signalgens.sim.keysight); Rigol and
Tektronix against a table fake that answers in each vendor's documented reply format, checking
the exact command strings the manuals give."""
import numpy as np
import pytest

from signalgens.base import InstrumentError
from signalgens.drivers.scpi_generic import Keysight33200, RigolDG, TektronixAFG
from signalgens.sim import EmulatedResource, SimulatedKeysight


# --- Keysight (emulated 33522B) -------------------------------------------------------------------
def keysight(**kw):
    g = SimulatedKeysight(**kw)
    g.connect()
    return g


def test_keysight_settings_in_the_common_words():
    g = keysight()
    ch = g.settings()["channels"]["1"]
    assert ch == {"output": False, "shape": "sine", "frequency": 1000.0, "amplitude": 0.1, "offset": 0.0,
                  "high": 0.05, "low": -0.05, "phase": 0.0, "load": 50.0, "polarity": "normal", "mode": "continuous"}
    assert "VOLT:UNIT VPP" in g.emulator.sent[2]                     # amplitudes in Vpp, set on connect


def test_keysight_level_order_avoids_the_settings_conflict():
    g = keysight()
    g.configure(1, amplitude=8, offset=0)                             # into 50 ohm: |offset| + amp/2 <= 5 V
    got = g.configure(1, amplitude=1, offset=4)                       # shrink first, then move: no -221
    assert got["amplitude"] == pytest.approx(1) and got["offset"] == pytest.approx(4)
    got = g.configure(1, amplitude=8, offset=0)                       # move first, then grow: no -221
    assert got["amplitude"] == pytest.approx(8) and got["offset"] == pytest.approx(0)


def test_keysight_errors_are_raised_after_the_read_back():
    g = keysight()
    with pytest.raises(InstrumentError, match="-222") as e:
        g.configure(1, frequency=1e9)
    assert "sine 30 MHz" in str(e.value)                              # what it set, in the message


def test_keysight_high_z_and_the_load_rescale():
    g = keysight()
    g.configure(2, amplitude=1)
    got = g.configure(2, load="highz")
    assert got["load"] == "highz" and got["amplitude"] == pytest.approx(2.0)
    assert "OUTP2:LOAD INF" in g.emulator.sent


def test_keysight_triangle_reads_back_as_a_ramp_at_50_percent():
    g = keysight()
    g.emulator.ch[1]["FUNC"] = "TRI"
    ch = g.settings(1)["channels"]["1"]
    assert ch["shape"] == "ramp" and ch["symmetry"] == 50.0


def test_keysight_arb_upload_as_a_little_endian_dac_block():
    g = keysight()
    got = g.load_arb(1, np.linspace(-1, 1, 100), sample_rate=1e5)
    assert got["shape"] == "arb" and got["arb"] == "INSTHUB" and got["sample_rate"] == 1e5
    codes = g.emulator.volatile[1]["INSTHUB"]
    assert codes[0] == -32767 and codes[-1] == 32767 and codes.size == 100


# --- a table fake for Rigol and Tektronix ---------------------------------------------------------------
class TableFake:
    """Answers a query from `replies` (by its header, without a leading ':'); a set stores its
    value as the next reply to that header, through `echo` (what the instrument would say back)."""

    def __init__(self, replies: dict, echo=lambda head, value: value):
        self.replies = dict(replies)
        self.echo = echo
        self.sent: list[str] = []
        self.unplugged = False

    def handle(self, message: bytes):
        text = message.decode().strip()
        self.sent.append(text)
        head, _, arg = text.partition(" ")
        key = head.lstrip(":").rstrip("?").upper()
        if head.endswith("?"):
            return self.replies[key]
        self.replies[key] = self.echo(key, arg)
        return None


def attach(driver, fake):
    driver._res = EmulatedResource(fake)
    driver.idn_string = fake.replies["*IDN"]
    driver.on_connect()
    return driver


RIGOL = {"*IDN": "Rigol Technologies,DG1062Z,DG1ZA000000001,00.01.03", "*OPC": "1", "SYST:ERR": '0,"No error"',
         "SOUR1:FUNC": "SQU", "SOUR1:FREQ": "1.000000E+03", "SOUR1:VOLT": "5.000000E+00",
         "SOUR1:VOLT:OFFS": "1.000000E+00", "SOUR1:VOLT:HIGH": "3.500000E+00", "SOUR1:VOLT:LOW": "-1.500000E+00",
         "SOUR1:PHAS": "1.000000E+01", "SOUR1:FUNC:SQU:DCYC": "4.500000E+01", "OUTP1": "ON",
         "OUTP1:IMP": "9.900000E+37", "OUTP1:POL": "INVERTED"}


def test_rigol_replies_parse_long_words_and_infinity():
    g = attach(RigolDG("dg", "TCPIP0::x::5555::SOCKET"), TableFake(RIGOL))
    assert g.n_channels == 2
    ch = g._read_channel(1)
    assert ch == {"output": True, "shape": "square", "frequency": 1e3, "amplitude": 5.0, "offset": 1.0, "high": 3.5,
                  "low": -1.5, "phase": 10.0, "duty": 45.0, "load": "highz", "polarity": "inverted",
                  "mode": "continuous"}


def test_rigol_commands_have_the_leading_colon_bare_numbers_and_integer_ohms():
    fake = TableFake(RIGOL)
    g = attach(RigolDG("dg", "TCPIP0::x::5555::SOCKET"), fake)
    cur = g._read_channel(1)
    n = len(fake.sent)
    g._apply(1, {"load": 50.0, "shape": "pulse", "width": 1e-6, "polarity": "normal"}, cur)
    assert fake.sent[n:] == [":OUTP1:IMP 50", ":SOUR1:FUNC PULS", ":SOUR1:PULS:WIDT 1e-06", ":OUTP1:POL NORM",
                             "*OPC?"]


TEK = {"*IDN": "TEKTRONIX,AFG31252,C010446,SCPI:99.0 FV:1.6.1", "*OPC": "1", "SYST:ERR": '0,"No error"',
       "SOUR1:FUNC": "PULS", "SOUR1:FREQ": "1.0000000000E+6", "SOUR1:VOLT": "1.000", "SOUR1:VOLT:OFFS": "0.000",
       "SOUR1:VOLT:HIGH": "0.500", "SOUR1:VOLT:LOW": "-0.500", "SOUR1:PULS:WIDT": "5.0E-7", "SOUR1:PULS:DCYC": "50.0",
       "SOUR1:PULS:TRAN:LEAD": "1.0E-8", "SOUR1:PULS:TRAN:TRA": "1.0E-8", "SOUR1:PULS:DEL": "0.0",
       "SOUR1:PHAS": "1.5707963", "OUTP1:STAT": "1", "OUTP1:IMP": "9.9E+37", "OUTP1:POL": "NORM"}


def test_tektronix_answers_phases_in_radians_and_takes_them_in_degrees():
    fake = TableFake({**TEK, "SOUR1:FUNC": "SIN"})
    g = attach(TektronixAFG("afg", "TCPIP0::x::INSTR"), fake)
    ch = g._read_channel(1)
    assert ch["phase"] == pytest.approx(90.0, abs=1e-4) and ch["load"] == "highz" and ch["output"] is True
    g._apply(1, {"phase": 45.0}, ch)
    assert "SOUR1:PHAS 45DEG" in fake.sent


def test_tektronix_pulses_and_no_square_duty():
    g = attach(TektronixAFG("afg", "TCPIP0::x::INSTR"), TableFake(TEK))
    ch = g._read_channel(1)
    assert ch["shape"] == "pulse" and ch["width"] == 5e-7 and ch["duty"] == 50.0 and ch["delay"] == 0.0
    assert "duty" not in g.shape_keys["square"]


def test_the_afg1000_has_no_high_low_polarity_nor_opc():
    fake = TableFake({**TEK, "*IDN": "TEKTRONIX,AFG1062,1331030,SCPI:99.0 FV:2.0.0", "SOUR1:FUNC": "SIN"})
    g = attach(TektronixAFG("afg", "USB0::x::INSTR"), fake)
    ch = g._read_channel(1)
    assert "high" not in ch and "polarity" not in ch
    assert not any(m.startswith(("SOUR1:VOLT:HIGH", "OUTP1:POL", "*OPC", "SOUR1:VOLT:UNIT")) for m in fake.sent)


def test_the_33220a_takes_no_channel_suffix():
    fake = TableFake({"*IDN": "Agilent Technologies,33220A,0,2.02-2.02-22-2", "*OPC": "1", "SYST:ERR": '+0,"No error"',
                      "FUNC": "USER", "FREQ": "+1.0000000000000E+03", "VOLT": "+1.0000000000000E+00",
                      "VOLT:OFFS": "+0.0000000000000E+00", "VOLT:HIGH": "+5.0000000000000E-01",
                      "VOLT:LOW": "-5.0000000000000E-01", "PHAS": "+0.0000000000000E+00", "OUTP": "0",
                      "OUTP:LOAD": "+9.9000000000000E+37", "OUTP:POL": "NORM"})
    g = attach(Keysight33200("k", "TCPIP0::x::5025::SOCKET"), fake)
    ch = g._read_channel(1)
    assert g.n_channels == 1 and ch["shape"] == "arb" and ch["load"] == "highz"
    assert all(not m.startswith(("SOUR", "OUTP1")) for m in fake.sent)
