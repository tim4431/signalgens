"""The Siglent SDG driver: reply parsing on replies recorded from an SDG2042X (firmware
2.01.01.38R4, 2026-11-26), and the driver against the emulated SDG (signalgens.sim.sdg), which
behaves as that instrument did: silent clamping, the load rescale, MDWV/BTWV parameters dropped
while their state is off, a spurious -108 after WVDT?."""
import numpy as np
import pytest

from signalgens import common
from signalgens.base import InstrumentError
from signalgens.common import LimitError
from signalgens.drivers import siglent_sdg as sdg
from signalgens.sim import SDGEmulator, SimulatedSDG

# Recorded from the SDG2042X.
SQUARE = ("C2:BSWV WVTP,SQUARE,FRQ,10000HZ,PERI,0.0001S,AMP,3.3V,AMPVRMS,1.65Vrms,AMPDBM,0dBm,MAX_OUTPUT_AMP,20V,"
          "OFST,1.65V,HLEV,3.3V,LLEV,2.22045e-16V,PHSE,0,DUTY,50")
PULSE = ("C2:BSWV WVTP,PULSE,FRQ,1000HZ,PERI,0.001S,AMP,1V,AMPVRMS,0.5Vrms,AMPDBM,0dBm,MAX_OUTPUT_AMP,20V,OFST,0V,"
         "HLEV,0.5V,LLEV,-0.5V,DUTY,20,WIDTH,0.0002,RISE,8.4e-09S,FALL,8.4e-09S,DLY,0")
MDWV_AM = ("C2:MDWV STATE,ON,AM,MDSP,SINE,SRC,INT,FRQ,100HZ,DEPTH,50,CARR,WVTP,SINE,FRQ,1000HZ,AMP,1V,"
           "AMPVRMS,0.3535Vrms,AMPDBM,0dBm,OFST,0V,PHSE,0")
BTWV = ("C2:BTWV STATE,ON,PRD,0.001S,STPS,0,TRSR,INT,TRMD,OFF,TIME,5,DLAY,6.76e-07S,GATE_NCYC,NCYC,CARR,WVTP,SQUARE,"
        "FRQ,10000HZ,AMP,3.3V,AMPVRMS,1.65Vrms,AMPDBM,0dBm,OFST,1.65V,PHSE,0,DUTY,50")


_made: list[SimulatedSDG] = []


@pytest.fixture(autouse=True)
def _nothing_dropped():
    """The emulated SDG drops a setting sent while it is busy with the one before, as the real one
    does: no test may lose one."""
    _made.clear()
    yield
    for g in _made:
        assert g.emulator.dropped == [], f"settings dropped: {g.emulator.dropped}"


def gen(**kw) -> SimulatedSDG:
    g = SimulatedSDG(**kw)
    g.connect()
    _made.append(g)
    return g


def test_the_emulator_drops_a_setting_sent_while_it_is_busy_as_the_sdg_does():
    emu = SDGEmulator()
    for m in (b"C2:BTWV STATE,OFF\n", b"C2:BSWV WVTP,SQUARE\n"):       # back to back, no query between
        emu.handle(m)
    assert emu.dropped == ["C2:BSWV WVTP,SQUARE"] and emu.ch[2]["WVTP"] == "SINE"


def sent_since(g, n):
    return [m for m in g.emulator.sent[n:] if not m.endswith("?")]


# --- identifying the series ------------------------------------------------------------------------
@pytest.mark.parametrize("idn, model, series", [
    ("Siglent Technologies,SDG2042X,SDG2XFBQ903260,2.01.01.38R4", "SDG2042X", "SDG2000X"),
    ("Siglent Technologies,SDG1062X Plus,SDG1XPLUS00041,V1P.1.1.1.40", "SDG1062X Plus", "SDG1000X Plus"),
    ("Siglent Technologies,SDG1032X,SDG1X0000000,1.01.01.33R1", "SDG1032X", "SDG1000X"),
    ("Siglent Technologies,SDG6022X,SDG08CEF472570,6.01.01.38R3", "SDG6022X", "SDG6000X"),
    ("Siglent Technologies,SDG6032X-E,X,6.01.01.28", "SDG6032X-E", "SDG6000X"),
    ("Siglent Technologies,SDG7102A,SDG1XAAD4R0004,1.1.1.35T", "SDG7102A", "SDG7000A"),
    ("*IDN SDG, SDG5162, 120465, 5.01.02.05, 02-00-00-21-24", "SDG5162", "SDG5000"),
    ("*IDN SDG SDG1025,00-00-00-13-22,1.01.01.10R1,20.234.3.", "SDG1025", "SDG1000"),
    ("Siglent Technologies,SDG830,X,1", "SDG830", "SDG800"),
])
def test_the_series_is_read_from_either_idn_format(idn, model, series):
    assert sdg.parse_model(idn) == model
    assert sdg.series_of(model).name == series


def test_model_specs_come_from_the_datasheets():
    assert sdg.model_spec("SDG2042X")["max_frequency"]["sine"] == 40e6
    assert sdg.model_spec("SDG1022X Plus")["max_frequency"]["square"] == 20e6
    assert sdg.model_spec("SDG9999X") == {}


# --- parsing replies --------------------------------------------------------------------------------
def test_recorded_replies_parse_by_key_whatever_their_units():
    p = sdg.pairs(sdg.body(SQUARE, "C2:BSWV"))
    assert p["WVTP"] == "SQUARE" and p["DUTY"] == "50" and sdg.number_or_word(p["FRQ"]) == 1e4
    p = sdg.pairs(sdg.body(PULSE, "C2:BSWV"))
    assert sdg.number_or_word(p["WIDTH"]) == pytest.approx(2e-4)           # WIDTH has no unit
    assert sdg.number_or_word(p["RISE"]) == pytest.approx(8.4e-9)
    assert sdg.body("ROSC INT,10MOUT,OFF") == "INT,10MOUT,OFF" and sdg.body("ON") == "ON"   # VOLTPRT?: no header


def test_sections_find_the_modulation_type_and_the_carrier_in_any_order():
    s = sdg.sections(sdg.body(MDWV_AM, "C2:MDWV"))
    assert s[""] == {"STATE": "ON"} and s["AM"]["DEPTH"] == "50" and s["CARR"]["WVTP"] == "SINE"
    doc = sdg.sections("AM,STATE,ON,MDSP,SINE,SRC,INT,FRQ,100HZ,DEPTH,100,CARR,WVTP,RAMP")   # the guide's order
    assert doc["AM"]["STATE"] == "ON" and doc["CARR"]["WVTP"] == "RAMP"
    b = sdg.sections(sdg.body(BTWV, "C2:BTWV"), markers=("CARR",))
    assert b[""]["TIME"] == "5" and b[""]["GATE_NCYC"] == "NCYC"


# --- settings in the common words ---------------------------------------------------------------------
def test_each_shape_reports_only_the_keys_it_takes():
    g = gen()
    for shape, extra, absent in (("square", "duty", "symmetry"), ("ramp", "symmetry", "duty"),
                                 ("pulse", "width", "phase"), ("noise", "stdev", "amplitude"),
                                 ("dc", "offset", "frequency"), ("arb", "arb", "duty")):
        ch = g.configure(1, shape=shape)
        assert ch["shape"] == shape and extra in ch and absent not in ch, (shape, ch)
    assert set(common.ALWAYS_KEYS) <= set(ch) and ch["mode"] == "continuous"


def test_settings_have_the_system_part_and_the_model():
    s = gen().settings()
    assert s["model"] == "SDG2042X" and set(s["channels"]) == {"1", "2"}
    assert s["system"] == {"reference": "internal", "reference_out": False, "phase_mode": "phase-locked"}


# --- configure -------------------------------------------------------------------------------------
def test_configure_sends_the_load_first_then_one_parameter_per_command_and_waits():
    g = gen()
    n = len(g.emulator.sent)
    g.configure(2, shape="square", frequency=1e4, high=3.3, low=0, load=50, output=True)
    sets = sent_since(g, n)
    assert sets[0] == "C2:OUTP LOAD,50" and sets[1] == "C2:BSWV WVTP,SQUARE"
    assert sets[2] == "C2:BSWV FRQ,10000"
    assert {sets[3], sets[4]} == {"C2:BSWV HLEV,3.3", "C2:BSWV LLEV,0"}
    assert sets[-1] == "C2:OUTP ON"                                              # on last
    assert "*OPC?" in g.emulator.sent[n:]


def test_what_the_sdg_clamps_silently_is_reported():
    g = gen()
    got = g.configure(1, frequency=1e8)
    assert got["frequency"] == 40e6
    assert g.last_differences == ["frequency: asked 100 MHz, got 40 MHz"]


def test_a_shape_the_series_lacks_is_refused_before_anything_is_sent():
    g = gen()                                       # the SDG2000X has no PRBS (it would ignore it silently)
    n = len(g.emulator.sent)
    with pytest.raises(ValueError, match="no prbs shape"):
        g.configure(1, shape="prbs")
    assert sent_since(g, n) == []
    assert "prbs" in gen(sim_model="SDG6022X").shapes


def test_changing_the_load_rescales_the_levels_as_the_sdg_does():
    g = gen()
    g.configure(1, amplitude=1, offset=0.5)
    got = g.configure(1, load=50)
    assert got["amplitude"] == pytest.approx(0.5) and got["offset"] == pytest.approx(0.25)
    got = g.configure(1, load="highz", amplitude=2)                # levels asked with the load: as asked
    assert got["amplitude"] == pytest.approx(2.0)


def test_a_shape_change_ends_a_burst_and_says_so_and_the_same_shape_is_not_resent():
    g = gen()
    g.configure(2, shape="square")
    g.set_burst(2, True, TIME=5)
    n = len(g.emulator.sent)
    got = g.configure(2, shape="square", frequency=2e3)               # the shape it has: not resent
    assert got["mode"] == "burst" and "C2:BSWV WVTP,SQUARE" not in g.emulator.sent[n:]
    got = g.configure(2, shape="sine")                                # as the SDG does: the burst ends
    assert got["mode"] == "continuous" and "mode: was burst, now continuous" in g.last_differences


# --- limits ----------------------------------------------------------------------------------------
def test_a_change_beyond_the_limits_is_refused_and_nothing_is_sent():
    g = gen(limits={"ch1": {"vmax": 1.0, "vmin": -1.0}})
    g.configure(1, amplitude=1, offset=0)
    n = len(g.emulator.sent)
    with pytest.raises(LimitError, match="above vmax"):
        g.configure(1, offset=0.8)
    assert sent_since(g, n) == []
    g.configure(2, amplitude=10)                                     # channel 2 has no limits


def test_the_load_rescale_is_predicted_so_a_highz_switch_that_would_double_the_levels_is_refused():
    g = gen(limits={"all": {"vmax": 0.6}})
    g.configure(1, load=50, amplitude=1.0, offset=0)                  # high 0.5 V, shown for 50 ohm
    n = len(g.emulator.sent)
    with pytest.raises(LimitError, match="above vmax"):
        g.configure(1, load="highz")                                 # the SDG would show (and mean) 1.0 V
    assert sent_since(g, n) == []
    assert g.configure(1, load="highz", amplitude=1.0)["high"] == pytest.approx(0.5)   # with levels: as asked


def test_switching_an_output_on_checks_the_present_levels():
    g = gen(limits={"ch1": {"vmax": 1.0}})
    g.emulator.ch[1]["AMP"] = 8.0                                     # turned up on the front panel
    with pytest.raises(LimitError, match="switching the output on"):
        g.output(1, True)
    assert g.output(1) is False


def test_a_read_back_outside_the_limits_switches_the_output_off():
    g = gen(limits={"ch1": {"vmax": 2.5}})
    g.configure(1, amplitude=4, offset=0, output=True)
    g.emulator.ch[1]["OFST"] = 3.0                                    # changed on the front panel meanwhile
    with pytest.raises(LimitError, match="output switched off"):
        g.configure(1, frequency=2e3)
    assert g.emulator.out[1]["STATE"] is False


def test_am_peaks_count_against_the_limits():
    g = gen(limits={"ch1": {"vmax": 1.0, "vmin": -1.0}})
    g.configure(1, amplitude=1.0, offset=0)                           # +-0.5 V, but AM 100 % peaks at +-1.0 V
    g.set_modulation(1, True, "AM", DEPTH=100)
    with pytest.raises(LimitError, match="this modulation"):
        g.set_modulation(1, True, "AM", DEPTH=120)
    with pytest.raises(LimitError):
        g.configure(1, amplitude=1.2)                                 # (1 + 1) * 0.6 = 1.2 V peak


def test_limits_cannot_be_changed_over_the_driver_and_are_reported():
    g = gen(limits={"ch2": {"max_frequency": 1e6}})
    assert g.get_limits() == {"1": {}, "2": {"max_frequency": 1e6}}
    with pytest.raises(LimitError):
        g.set_sweep(2, True, START=1e3, STOP=2e6)


# --- modulation, sweep, burst ------------------------------------------------------------------------
def test_state_on_goes_first_then_each_parameter_alone_as_the_sdg_drops_them_otherwise():
    g = gen()
    n = len(g.emulator.sent)
    m = g.set_modulation(2, True, "AM", FRQ=200, DEPTH=50)
    assert sent_since(g, n)[:3] == ["C2:MDWV STATE,ON", "C2:MDWV AM,FRQ,200", "C2:MDWV AM,DEPTH,50"]
    assert m["type"] == "AM" and m["AM"]["DEPTH"] == 50 and m["AM"]["FRQ"] == 200
    assert g.settings(2)["channels"]["2"]["mode"] == "am"
    b = g.set_burst(2, True, TIME=3, TRSR="MAN")
    assert b["TIME"] == 3 and b["TRSR"] == "MAN" and g.settings(2)["channels"]["2"]["mode"] == "burst"
    g.trigger(2)
    assert g.emulator.triggers[2] == 1
    g.set_burst(2, False)
    assert g.settings(2)["channels"]["2"]["mode"] == "continuous"


def test_a_sweep_reads_back():
    g = gen()
    s = g.set_sweep(1, True, START=100, STOP=1e4, TIME=0.5)
    assert s["START"] == 100 and s["STOP"] == 1e4 and s["TIME"] == 0.5
    assert g.settings(1)["channels"]["1"]["mode"] == "sweep"


# --- arbitrary waveforms ------------------------------------------------------------------------------
def test_load_arb_uploads_the_codes_selects_them_and_sets_the_levels_from_the_volts():
    g = gen()
    volts = np.linspace(-0.2, 0.6, 1000)
    got = g.load_arb(2, volts, frequency=1e3)
    assert got["shape"] == "arb" and got["arb"] == "insthub" and got["frequency"] == 1e3
    assert got["amplitude"] == pytest.approx(0.8) and got["offset"] == pytest.approx(0.2)
    codes = np.frombuffer(g.emulator.user["insthub"], "<i2")
    assert codes[0] == -32768 and codes[-1] == 32767 and codes.size == 1000
    assert np.array_equal(g.read_waveform("insthub"), codes)
    assert g.get_errors() == []          # the -108 that WVDT? leaves was cleared with the read


def test_a_sample_rate_plays_point_by_point_with_truearb():
    g = gen()
    got = g.load_arb(1, np.sin(np.linspace(0, 2 * np.pi, 500, endpoint=False)), sample_rate=1e6)
    assert got["sample_rate"] == 1e6 and got["frequency"] == pytest.approx(2e3) and got["arb"] == "insthub"
    assert g.get_sample_rate(1) == {"MODE": "TARB", "VALUE": 1e6}
    g.load_arb(1, np.linspace(-1, 1, 100), frequency=500)
    assert g.get_sample_rate(1) == {"MODE": "DDS"}                     # frequency: back to DDS


def test_uploads_that_could_harm_the_sdg_are_refused():
    g = gen()
    with pytest.raises(ValueError):
        g.load_arb(1, [0.0, 1.0, 0.5], frequency=1e3)                 # under 8 points (16 bytes)
    vxi = SimulatedSDG(resource="TCPIP0::10.0.0.1::INSTR")
    vxi.connect()
    with pytest.raises(InstrumentError, match="5025::SOCKET"):
        vxi.load_arb(1, np.linspace(-1, 1, 1000), frequency=1e3)


def test_the_sdg1000x_never_gets_a_0x0a_byte_in_its_wave_data():
    g = gen(sim_model="SDG1032X")
    target = np.round(np.linspace(-32768, 32767, 4096)).astype(np.int64)
    g.load_arb(1, (target + 0.5) / 32767.5, frequency=1e3, volts=False)   # exactly these codes
    data = g.emulator.user["insthub"]
    assert b"\n" not in data
    got = np.frombuffer(data, "<i2").astype(np.int64)
    assert np.max(np.abs(got - target)) <= 129                       # at most half a high-byte step


def test_stored_waveforms_are_selected_by_name_or_index():
    g = gen()
    assert {"index": 2, "name": "StairUp"} in g.list_waveforms()
    assert g.configure(1, shape="arb", arb="Sinc")["arb"] == "Sinc"
    g.load_arb(2, np.linspace(-1, 1, 64), frequency=1e3, name="ramp64")
    assert "ramp64" in g.list_waveforms(user=True)
    assert g.configure(1, arb="ramp64")["arb"] == "ramp64"
    with pytest.raises(ValueError, match="no arbitrary waveform named"):
        g.configure(1, arb="nonesuch")                                # the SDG would ignore it silently


# --- the rest ---------------------------------------------------------------------------------------------
def test_restore_puts_back_a_snapshot():
    g = gen()
    g.configure(2, shape="square", frequency=1e4, high=3.3, low=0, output=True)
    snap = g.settings()
    g.configure(2, shape="sine", frequency=5, amplitude=1, output=False)
    back = g.restore(snap)
    assert back["channels"]["2"] == snap["channels"]["2"]


def test_outputs_off_switches_every_channel_off():
    g = gen()
    g.output(1, True)
    g.output(2, True)
    assert g.outputs_off() == [False, False]


def test_an_unknown_command_shows_in_the_error_queue_and_a_dead_link_drops_the_connection():
    g = gen()
    g.scpi_write("C1:FOO 1")
    assert g.get_errors() == ['-113,"Undefined header;C1:FOO 1"']
    g.emulator.unplugged = True
    with pytest.raises(OSError):
        g.settings()
    assert not g.connected
    g.emulator.unplugged = False
    assert g.settings(1)["channels"]["1"]["shape"] == "sine"          # reconnected


def test_the_emulator_takes_the_series_it_is_told():
    assert SDGEmulator("SDG6022X").series.name == "SDG6000X"
    with pytest.raises(ValueError):
        SDGEmulator("SDG1025")                                        # legacy: not emulated
