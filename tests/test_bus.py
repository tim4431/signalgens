"""The bus device (signalgens.bus.SignalGenerator) on the simulated SDG, served in-process, and
the server file and manifest against the code."""
import subprocess
import sys
import tomllib

import insthub
import numpy as np
import pytest
from conftest import ROOT, wait_for

from signalgens import bus
from signalgens.bus import SignalGenerator

_n = 0


def _name(prefix):
    global _n
    _n += 1
    return f"{prefix}-{_n}"


@pytest.fixture
def served(request):
    opts = getattr(request, "param", {})
    name = _name("sdg")
    dev = SignalGenerator(name, "simulated", refresh_s=0.05, **opts)
    srv = insthub.Server(name, [dev], ipc=False).start()
    p = srv.device(name)
    wait_for(lambda: "model" in p.state())
    yield dev, p
    srv.stop()


def test_the_device_says_what_it_is_for_insthub_and_agents(served):
    _dev, p = served
    d = p.bus.describe()
    assert d["extension"] == "signalgens" and d["simulated"] is True and d["address"] == "simulator"
    assert {n for n, c in d["commands"].items() if c.get("dangerous")} == {"scpi_query", "scpi_write",
                                                                           "scpi_query_block"}
    cfg = d["commands"]["configure"]
    for key in ("shape", "frequency", "amplitude", "offset", "high", "low", "load", "output"):
        assert key in cfg["signature"]
    assert cfg["params"]["frequency"] == {"unit": "Hz", "min": 0, "max": 40e6}      # from the model
    assert cfg["params"]["channel"]["max"] == 2


def test_the_tile_shows_the_model_and_a_line_per_channel(served):
    _dev, p = served
    plain = [k for k, v in p.state().items() if isinstance(v, (bool, int, float, str))]
    assert plain[:4] == ["model", "ch1", "ch2", "address"]
    assert p.state()["ch1"] == "off sine 1 kHz, 4 Vpp (High-Z)"
    p.configure(1, shape="square", frequency=1e4, high=3.3, low=0, output=True)
    assert p.state()["ch1"] == "ON  square 10 kHz, 3.3 Vpp, +1.65 V (High-Z)"


def test_configure_returns_the_channel_and_notes_what_was_clamped(served):
    _dev, p = served
    got = p.configure(2, frequency=1e8)
    assert got["frequency"] == 40e6
    assert p.state()["note"] == "frequency: asked 100 MHz, got 40 MHz"


@pytest.mark.parametrize("served", [{"limits": {"ch1": {"vmax": 1.0, "vmin": -1.0}}}], indirect=True)
def test_limits_from_the_server_file_hold_over_the_bus(served):
    _dev, p = served
    assert p.get_limits()["1"] == {"vmax": 1.0, "vmin": -1.0}
    p.configure(1, amplitude=1.0)
    with pytest.raises(Exception, match="above vmax"):
        p.configure(1, amplitude=3.0)
    with pytest.raises(Exception, match="above vmax"):
        p.load_arb(1, np.linspace(0, 2, 100), frequency=1e3)


@pytest.mark.parametrize("served", [{"limits": {"ch1": {"vmax": 1.0}}}], indirect=True)
def test_a_front_panel_change_beyond_the_limits_switches_the_output_off(served):
    dev, p = served
    p.configure(1, amplitude=1.0, offset=0, output=True)
    dev.emulator.ch[1]["AMP"] = 6.0                                   # turned up on the front panel
    wait_for(lambda: dev.emulator.out[1]["STATE"] is False, seconds=5)
    wait_for(lambda: "output switched off" in (p.state().get("note") or ""), seconds=5)


def test_a_front_panel_change_reaches_the_state_within_seconds(served):
    dev, p = served
    p.settings()
    dev.emulator.ch[2]["FRQ"] = 1234.0
    wait_for(lambda: p.state()["settings"]["channels"]["2"]["frequency"] == 1234.0, seconds=5)


def test_restore_and_outputs_off_over_the_bus(served):
    _dev, p = served
    p.configure(2, shape="ramp", frequency=200, amplitude=1, output=True)
    snap = p.settings()
    p.configure(2, shape="sine", frequency=5e3)
    assert p.restore(snap)["channels"]["2"]["shape"] == "ramp"
    assert p.outputs_off() == [False, False]
    assert p.state()["ch2"].startswith("off ramp")


def test_an_unplugged_generator_shows_a_link_error_and_comes_back(served):
    dev, p = served
    dev.emulator.unplugged = True
    with pytest.raises(Exception):
        p.settings()
    assert p.state().get("link_error")
    dev.emulator.unplugged = False
    wait_for(lambda: _ok(p), seconds=8)


def _ok(p) -> bool:
    try:
        p.settings(1)
        return True
    except Exception:
        return False


def test_a_second_server_refuses_a_generator_that_another_server_already_holds(monkeypatch):
    monkeypatch.setattr(bus, "other_holder", lambda resource: "'sdg2042x' on the server 'signalgens' (pid 1)")
    dev = SignalGenerator(_name("dup"), "siglent_sdg", "TCPIP0::192.0.2.9::5025::SOCKET")
    with pytest.raises(RuntimeError, match="already holds TCPIP0::192.0.2.9::5025::SOCKET"):
        dev.open()


def test_another_process_holding_the_address_is_found():
    """A real second process: the guard asks every insthub server on this computer."""
    name = _name("held")
    resource = f"TCPIP0::192.0.2.{_n}::5025::SOCKET"
    code = (f"import insthub; from signalgens.bus import SignalGenerator; "
            f"insthub.serve(SignalGenerator({name!r}, 'simulated', {resource!r}))")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        wait_for(lambda: any(name in s.get("devices", []) for s in insthub.discover()), seconds=15, step=0.1)
        assert name in (bus.other_holder(resource) or "")
        assert bus.other_holder("TCPIP0::192.0.2.250::5025::SOCKET") is None
    finally:
        proc.terminate()
        proc.wait(5)


def test_a_wrong_limits_table_stops_the_server_at_start():
    with pytest.raises(TypeError, match="unknown"):
        SignalGenerator(_name("bad"), "simulated", limits={"ch1": {"vmaxx": 1}})


def test_instruments_toml_makes_generator_devices_that_say_what_they_are():
    from insthub import config

    _server, devices = config.load(ROOT / "instruments.toml")
    assert {d.name for d in devices} >= {"sdg2042x"}
    for d in devices:
        assert d.extension == "signalgens" and d.simulated is False
        assert d.address.endswith("::5025::SOCKET")


def test_the_extension_manifest_fits_the_code():
    from insthub import config

    with open(ROOT / "insthub-extension.toml", "rb") as f:
        man = tomllib.load(f)
    assert man["extension"]["id"] == SignalGenerator.extension
    assert man["extension"]["version"] == SignalGenerator.extension_version
    for name, spec in man["devices"].items():
        d = config.build_device(name, {k: v for k, v in spec.items() if k != "doc"})
        assert d.extension == "signalgens"
        assert d.simulated is name.endswith("-sim")
