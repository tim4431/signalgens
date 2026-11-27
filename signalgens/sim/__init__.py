"""Simulated generators: the REAL drivers talking to an emulated instrument over an emulated link.

    model = "simulated"              # in instruments.toml: the Siglent driver on an emulated SDG
    sim_model = "SDG2042X"           # which SDG (any X-series model: SDG1032X, SDG6022X, ...)
    model = "simulated_keysight"     # the Keysight driver on an emulated 33522B

Because the driver is the real one, a simulator exercises every line a real instrument would,
from the common words down to the SCPI strings: it stands in for hardware in tests, demos and
scripts.  Its data is marked simulated everywhere (`simulated = True`: insthub shows SIM).
`emulator.unplugged = True` makes every call fail with OSError, like a dead link (on the bus:
`SignalGenerator.emulator.unplugged = True`; the emulator outlives reconnects, as an
instrument keeps its settings).

The emulators reply as recorded from an SDG2042X (signalgens/sim/sdg.py) and as Keysight's
guide documents (signalgens/sim/keysight.py).
"""
from __future__ import annotations

from ..drivers.scpi_generic import Keysight33500
from ..drivers.siglent_sdg import SiglentSDG
from .keysight import KeysightEmulator
from .link import EmulatedResource, Unplugged
from .sdg import SDGEmulator

__all__ = ["EmulatedResource", "KeysightEmulator", "SDGEmulator", "SimulatedKeysight", "SimulatedSDG", "Unplugged"]


class SimulatedSDG(SiglentSDG):
    """The Siglent driver on an emulated SDG (sim_model: "SDG2042X", "SDG1032X", "SDG6022X", ...)."""

    simulated = True
    driver_name = "Siglent SDG (simulated)"
    upload_settle_s_per_100kB = 0.0
    min_reconnect_interval_s = 0.0

    def __init__(self, name: str = "sdg-sim", resource: str = "simulator", emulator: SDGEmulator | None = None,
                 sim_model: str = "SDG2042X", latency: float = 0.0, **options):
        super().__init__(name, resource, **options)
        self.emulator = emulator or SDGEmulator(sim_model)
        self.latency = float(latency)

    @classmethod
    def new_emulator(cls, sim_model: str = "SDG2042X", **_) -> SDGEmulator:
        return SDGEmulator(sim_model)

    def _open_resource(self):
        return EmulatedResource(self.emulator, self.latency)


class SimulatedKeysight(Keysight33500):
    """The Keysight 33500 driver on an emulated 33522B."""

    simulated = True
    driver_name = "Keysight 33500B/33600A (simulated)"
    min_reconnect_interval_s = 0.0

    def __init__(self, name: str = "keysight-sim", resource: str = "simulator",
                 emulator: KeysightEmulator | None = None, sim_model: str = "33522B", latency: float = 0.0,
                 **options):
        super().__init__(name, resource, **options)
        self.emulator = emulator or KeysightEmulator(sim_model)
        self.latency = float(latency)

    @classmethod
    def new_emulator(cls, sim_model: str = "33522B", **_) -> KeysightEmulator:
        return KeysightEmulator(sim_model)

    def _open_resource(self):
        return EmulatedResource(self.emulator, self.latency)
