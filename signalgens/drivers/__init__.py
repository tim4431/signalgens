"""Driver registry: `model = "<key>"` in instruments.toml -> class.  Imported lazily, so that
importing the registry does not need pyvisa."""
from __future__ import annotations

import importlib

DRIVERS = {
    # Siglent SDG800 / SDG1000 / SDG1000X / SDG1000X Plus / SDG2000X / SDG5000 / SDG6000X / SDG7000A:
    # one driver, the series is read from *IDN?
    "siglent_sdg": "signalgens.drivers.siglent_sdg:SiglentSDG",
    # Standard-SCPI generators, one class per command dialect
    "keysight_33500": "signalgens.drivers.scpi_generic:Keysight33500",   # 33500B, 33600A (and 33200 series)
    "rigol_dg": "signalgens.drivers.scpi_generic:RigolDG",               # DG800, DG900, DG1000Z, DG2000, DG4000
    "tektronix_afg": "signalgens.drivers.scpi_generic:TektronixAFG",     # AFG1000, AFG3000, AFG31000
    # No hardware: the Siglent driver talking to an emulated SDG (sim_model = "SDG2042X", ...)
    "simulated": "signalgens.sim:SimulatedSDG",
    "simulated_keysight": "signalgens.sim:SimulatedKeysight",
}


def load_driver(key: str):
    """Return the driver class for a registry key or a 'package.module:Class' path."""
    target = DRIVERS.get(key, key)
    if ":" not in target:
        raise KeyError(f"unknown driver {key!r}; known: {sorted(DRIVERS)} (or use 'module:Class')")
    module, cls = target.split(":", 1)
    return getattr(importlib.import_module(module), cls)
