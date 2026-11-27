"""Drivers for the lab's function / arbitrary waveform generators, and their devices on insthub.

    signalgens.common      the words every generator shares (shapes, settings, limits)
    signalgens.generator   Generator: the common interface, written once for every make
    signalgens.drivers     Siglent SDG (every series), Keysight 33500/33600, Rigol DG, Tektronix AFG
    signalgens.sim         emulated instruments (no hardware): the real drivers on a fake SCPI link
    signalgens.bus         SignalGenerator: one of these drivers as an insthub device

Serve them:   insthub serve instruments.toml
Use them:     sdg = insthub.device("sdg2042x"); sdg.configure(1, shape="sine", frequency=1e3)
"""
__version__ = "0.1.0"
