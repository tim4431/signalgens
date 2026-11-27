"""The common vocabulary (signalgens.common): plain Python, no instrument."""
import math

import pytest

from signalgens import common
from signalgens.base import parse_number


def test_numbers_with_units_as_the_instruments_send_them():
    assert parse_number("1000HZ") == 1000
    assert parse_number("4V") == 4
    assert parse_number("1.414Vrms") == pytest.approx(1.414)
    assert parse_number("0.001S") == pytest.approx(1e-3)
    assert parse_number("1e-08S") == pytest.approx(1e-8)
    assert parse_number("1kHZ") == 1e3 and parse_number("2.5MHZ") == 2.5e6
    assert parse_number("20mV") == pytest.approx(0.02)
    assert parse_number("+9.90000000000000E+37") == pytest.approx(9.9e37)
    assert parse_number("-2V") == -2


def test_words_are_normalized_from_any_vendor_spelling():
    assert common.norm_shape("SIN") == "sine" and common.norm_shape("Square") == "square"
    assert common.norm_shape("USER") == "arb" and common.norm_shape("PULS") == "pulse"
    assert common.norm_load("HZ") == "highz" and common.norm_load(9.9e37) == "highz"
    assert common.norm_load(math.inf) == "highz" and common.norm_load("50") == 50.0
    assert common.norm_load("50 ohm") == 50.0
    assert common.norm_polarity("INVT") == "inverted" and common.norm_polarity("NOR") == "normal"
    assert common.norm_bool("ON") is True and common.norm_bool(0) is False
    with pytest.raises(ValueError):
        common.norm_shape("wobble")
    with pytest.raises(ValueError):
        common.norm_load(-5)


def test_a_request_is_cleaned_period_becomes_frequency_and_a_triangle_a_ramp():
    r = common.clean_request({"shape": "triangle", "period": 1e-3, "amplitude": 2, "output": "on"})
    assert r == {"shape": "ramp", "symmetry": 50.0, "frequency": pytest.approx(1e3), "amplitude": 2.0,
                 "output": True}


def test_a_key_the_shape_does_not_take_is_an_error_that_names_what_it_takes():
    with pytest.raises(ValueError, match="a sine does not take duty"):
        common.clean_request({"duty": 30}, current_shape="sine")
    assert common.clean_request({"shape": "square", "duty": 30})["duty"] == 30.0


def test_amplitude_and_high_low_together_must_agree():
    ok = common.clean_request({"amplitude": 2, "offset": 0, "high": 1, "low": -1})
    assert ok == {"amplitude": 2.0, "offset": 0.0}
    with pytest.raises(ValueError, match="either amplitude and offset, or high and low"):
        common.clean_request({"amplitude": 2, "high": 3})
    with pytest.raises(ValueError, match="below low"):
        common.clean_request({"high": -1, "low": 1})


def test_prospective_levels_follow_from_amplitude_offset_or_high_low():
    cur = {"shape": "sine", "amplitude": 2.0, "offset": 0.0, "high": 1.0, "low": -1.0}
    t = common.prospective(cur, {"offset": 1.0})
    assert (t["high"], t["low"]) == (2.0, 0.0)
    t = common.prospective(cur, {"high": 3.0})
    assert t["amplitude"] == 4.0 and t["offset"] == 1.0
    assert common.levels({"shape": "dc", "offset": 1.5}) == (1.5, 1.5)
    hi, lo = common.levels({"shape": "noise", "stdev": 0.1, "mean": 0.2})
    assert hi == pytest.approx(0.2 + common.NOISE_PEAK_SIGMAS * 0.1)


def test_levels_are_sent_in_an_order_that_stays_in_range():
    cur = {"amplitude": 10.0, "offset": 0.0, "high": 5.0, "low": -5.0}
    assert common.level_order(cur, {"amplitude": 1.0, "offset": 4.0}) == ["amplitude", "offset"]   # shrink first
    assert common.level_order(cur, {"amplitude": 20.0, "offset": 1.0}) == ["offset", "amplitude"]  # grow last
    assert common.level_order(cur, {"high": 9.0, "low": 6.0}) == ["high", "low"]      # moving up: high first
    assert common.level_order(cur, {"high": -6.0, "low": -9.0}) == ["low", "high"]    # moving down: low first


def test_limits_per_channel_and_for_all():
    lim = common.parse_limits({"ch1": {"vmax": 1.0, "vmin": -1.0}, "all": {"max_amplitude": 5}}, 2)
    assert lim[1] == {"max_amplitude": 5.0, "vmax": 1.0, "vmin": -1.0} and lim[2] == {"max_amplitude": 5.0}
    with pytest.raises(TypeError, match="unknown"):
        common.parse_limits({"ch1": {"vmaxx": 1}})
    with pytest.raises(TypeError, match="not a channel"):
        common.parse_limits({"ch9": {"vmax": 1}}, 2)
    with pytest.raises(ValueError, match="below vmin"):
        common.parse_limits({"ch1": {"vmax": -1, "vmin": 1}})


def test_limit_problems_say_what_is_out_of_the_window():
    lim = {"vmax": 1.0, "vmin": -0.5, "max_frequency": 1e6}
    assert common.limit_problems({"shape": "sine", "amplitude": 1.0, "offset": 0.0, "frequency": 1e3}, lim) == []
    probs = common.limit_problems({"shape": "sine", "amplitude": 2.0, "offset": 0.3, "frequency": 2e6}, lim)
    assert len(probs) == 3 and "above vmax" in probs[0] and "below vmin" in probs[1]
    assert common.limit_problems({"shape": "dc", "offset": 2.0}, lim)


def test_differences_name_what_the_instrument_rounded():
    d = common.differences({"frequency": 3e7, "shape": "sine"}, {"frequency": 2.5e7, "shape": "sine"})
    assert d == ["frequency: asked 30 MHz, got 25 MHz"]


def test_a_channel_summary_says_what_it_puts_out():
    ch = {"output": True, "shape": "sine", "frequency": 1e3, "amplitude": 2.0, "offset": 0.5, "load": "highz",
          "polarity": "normal", "mode": "continuous"}
    assert common.summary(ch) == "ON  sine 1 kHz, 2 Vpp, +500 mV (High-Z)"
    assert common.summary({"output": False, "shape": "dc", "offset": -1.0, "load": 50.0}) == "off dc, −1 V (50 Ω)"


def test_restorable_drops_what_is_only_reported():
    ch = {"output": True, "shape": "sine", "frequency": 1e3, "amplitude": 2.0, "offset": 0.0, "high": 1.0,
          "low": -1.0, "mode": "continuous", "load": "highz"}
    assert common.restorable(ch) == {"output": True, "shape": "sine", "frequency": 1e3, "amplitude": 2.0,
                                     "offset": 0.0, "load": "highz"}
