"""Tests need no generator and no network: emulated instruments (signalgens.sim) stand in for
them, talking to the real drivers through an emulated VISA link."""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def wait_for(cond, seconds: float = 5.0, step: float = 0.01):
    t = time.time()
    while not cond():
        assert time.time() - t < seconds, "timed out"
        time.sleep(step)
