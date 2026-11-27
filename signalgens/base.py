"""Instrument base class: one VISA connection, one lock, exposed methods.

Adapted from the oscilloscopes project (scopes/base.py), which runs the lab's
scopes on the same insthub.  Every method decorated with @expose:
  * takes the instrument lock, so concurrent callers are serialized,
  * connects lazily (and reconnects after a link failure),
  * drops the connection on a link-level error (timeout, socket error) so the
    next call starts from a clean stream instead of reading a stale reply.
Exposed methods are what signalgens.bus puts on insthub.  The class is also
usable directly in-process, without any server:

    from signalgens.drivers.siglent_sdg import SiglentSDG
    gen = SiglentSDG("sdg", "TCPIP0::10.108.57.40::5025::SOCKET")
    gen.configure(1, shape="sine", frequency=1e3, amplitude=0.5)
"""
from __future__ import annotations

import contextlib
import functools
import inspect
import logging
import re
import socket
import threading
import time

import pyvisa
from pyvisa.errors import VisaIOError

log = logging.getLogger("signalgens")

LINK_ERRORS = (VisaIOError, OSError, ConnectionError, TimeoutError, socket.timeout, EOFError)


class InstrumentError(RuntimeError):
    """The instrument answered, but not with what the driver expected (or reported an error)."""


def expose(fn):
    """Publish a driver method on the bus (and make it lock + connect)."""

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self.lock:
            self.connect()
            self._check_if_idle()
            try:
                return fn(self, *args, **kwargs)
            except LINK_ERRORS as e:
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("%s: link error in %s (%s); dropping connection", self.name, fn.__name__, e)
                self._drop()
                raise
            finally:
                self._last_used = time.monotonic()

    wrapper._exposed = True
    return wrapper


_NUM_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
# Multiplier letters accepted right after a number.  Lower-case 'm', 'u', 'n' count only before a
# unit letter ('mV', 'us', 'ns'); 'M' and 'k' always ('1MHZ', '10kHz').
_BIG = {"k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}
_SMALL = {"m": 1e-3, "u": 1e-6, "n": 1e-9}
_UNIT_LETTERS = ("V", "s", "S", "A", "H", "h", "W")


def parse_number(text: str) -> float:
    """First number in a reply, honoring a multiplier right after it
    ('1000HZ' -> 1000, '4V' -> 4, '1.414Vrms' -> 1.414, '1kHZ' -> 1e3, '20.0mV' -> 0.02,
    '+9.90000000000000E+37' -> 9.9e37)."""
    m = _NUM_RE.search(text)
    if not m:
        raise InstrumentError(f"no number in reply {text!r}")
    value = float(m.group(0))
    nxt, after = text[m.end():m.end() + 1], text[m.end() + 1:m.end() + 2]
    if nxt in _BIG and nxt != "M":
        value *= _BIG[nxt]
    elif nxt == "M" and after.upper() == "H":  # 1MHZ; but not 'M' of 'MAX'
        value *= 1e6
    elif nxt in _SMALL and after in _UNIT_LETTERS:
        value *= _SMALL[nxt]
    return value


def fmt(value: float) -> str:
    """A number as the instruments take it: enough digits for a 14-digit frequency, no units."""
    value = float(value)
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.12g}"


class Instrument:
    """Generic SCPI instrument over VISA.  Subclass per instrument family."""

    driver_name = "generic SCPI"
    default_timeout_s = 5.0
    #: Wait at least this long between connection attempts (fragile LAN stacks).
    min_reconnect_interval_s = 0.5
    #: After this much idle time, verify the link with a quick *IDN? before using it.
    idle_check_s = 60.0
    idle_check_timeout_s = 2.0
    read_termination = "\n"
    write_termination = "\n"
    encoding = "latin-1"
    #: This is not a simulator (see signalgens.sim).
    simulated = False

    def __init__(self, name: str, resource: str, timeout_s: float | None = None,
                 visa_library: str = "@py", description: str = "", **options):
        self.name = name
        self.resource = resource
        self.timeout_s = float(timeout_s or self.default_timeout_s)
        self.visa_library = visa_library
        self.description = description
        # Config keys matching a class-level number (idle_check_s, min_reconnect_interval_s, ...)
        # override it for this instrument.
        for key in list(options):
            default = getattr(type(self), key, None)
            if isinstance(default, (int, float)) and not isinstance(default, bool):
                setattr(self, key, type(default)(options.pop(key)))
        self.options = options
        self.lock = threading.RLock()
        self.idn_string: str | None = None
        self.last_error: str | None = None
        self.connected_since: float | None = None
        self.stats = {"connects": 0}
        self._rm = None
        self._res = None
        self._last_connect_attempt = 0.0
        self._last_used = time.monotonic()

    # ------------------------------------------------------------ connection
    @property
    def connected(self) -> bool:
        return self._res is not None

    def _open_resource(self):
        """The VISA resource (a simulator returns its emulator here)."""
        if self._rm is None:
            self._rm = pyvisa.ResourceManager(self.visa_library)
        res = self._rm.open_resource(self.resource, timeout=int(self.timeout_s * 1000))
        res.read_termination = self.read_termination
        res.write_termination = self.write_termination
        res.encoding = self.encoding
        res.chunk_size = 1 << 20
        return res

    def connect(self) -> None:
        with self.lock:
            if self._res is not None:
                return
            wait = self.min_reconnect_interval_s - (time.monotonic() - self._last_connect_attempt)
            if wait > 0:
                time.sleep(wait)
            self._last_connect_attempt = time.monotonic()
            self._res = self._open_resource()
            try:
                self.idn_string = self._query("*IDN?")
                self.on_connect()
            except Exception as e:
                self.last_error = f"connect failed: {type(e).__name__}: {e}"
                self._drop()
                raise
            self.connected_since = time.time()
            self.stats["connects"] += 1
            self.last_error = None
            log.info("%s: connected to %s (%s)", self.name, self.resource, self.idn_string)

    def _check_if_idle(self) -> None:
        """A long-idle connection may have been dropped by the instrument (or it was power-cycled):
        probe it with a short timeout and reconnect once if the probe fails."""
        if time.monotonic() - self._last_used < self.idle_check_s:
            return
        old = self._res.timeout
        try:
            self._res.timeout = int(self.idle_check_timeout_s * 1000)
            self._query("*IDN?")
            self._res.timeout = old
        except LINK_ERRORS as e:
            log.info("%s: idle link check failed (%s); reconnecting", self.name, e)
            self._drop()
            self.connect()
        self._last_used = time.monotonic()

    def disconnect(self) -> None:
        """Close the connection (the next exposed call reconnects)."""
        with self.lock:
            self._drop()

    def _drop(self) -> None:
        res, self._res = self._res, None
        self.connected_since = None
        self.on_disconnect()
        if res is not None:
            with contextlib.suppress(Exception):  # closing a broken link may fail; nothing to do
                res.close()

    def on_connect(self) -> None:
        """Hook: called after *IDN? succeeds on a new connection."""

    def on_disconnect(self) -> None:
        """Hook: invalidate any cached instrument state."""

    # ------------------------------------------------------------ low-level I/O (lock must be held)
    def _write(self, cmd: str) -> None:
        log.debug("%s <- %s", self.name, cmd)
        self._res.write(cmd)

    def _write_raw(self, data: bytes) -> None:
        """Bytes as they are (a binary upload): the caller adds the termination."""
        log.debug("%s <- %d bytes (%r...)", self.name, len(data), data[:48])
        self._res.write_raw(data)

    def _query(self, cmd: str) -> str:
        reply = self._res.query(cmd).strip()
        log.debug("%s -> %s", self.name, reply[:200])
        return reply

    def _query_float(self, cmd: str) -> float:
        return parse_number(self._query(cmd))

    def _read_block(self) -> bytes:
        """Read an IEEE 488.2 definite-length block ('#<n><len><data>'), skipping any
        reply header before '#', plus the trailing terminator."""
        res = self._res
        head = res.read_bytes(2)
        prefix = b""
        while not head.startswith(b"#"):
            prefix += head[:1]
            head = head[1:] + res.read_bytes(1)
            if len(prefix) > 256:
                raise InstrumentError(f"no block header in reply (starts {prefix[:40]!r})")
        ndigits = int(head[1:2])
        if ndigits == 0:
            raise InstrumentError("indefinite-length blocks are not supported")
        length = int(res.read_bytes(ndigits))
        data = res.read_bytes(length) if length else b""
        self._read_block_tail()
        return data

    def _read_block_tail(self) -> None:
        """Consume what follows a block (default: one newline)."""
        self._res.read_bytes(1)

    # ------------------------------------------------------------ exposed on every instrument
    @expose
    def identify(self) -> dict:
        """Manufacturer, model, serial number and firmware from *IDN?."""
        parts = [p.strip() for p in (self.idn_string or "").split(",")] + [""] * 4
        return {"manufacturer": parts[0], "model": parts[1], "serial": parts[2], "firmware": parts[3],
                "idn": self.idn_string}

    @expose
    def scpi_query(self, command: str) -> str:
        """Send a raw SCPI query and return the text reply (escape hatch for unwrapped features)."""
        self.on_raw_command(command)
        return self._query(command)

    @expose
    def scpi_write(self, command: str) -> None:
        """Send a raw SCPI command with no reply.  Bypasses the output limits."""
        self.on_raw_command(command)
        self._write(command)

    @expose
    def scpi_query_block(self, command: str) -> bytes:
        """Send a raw query whose reply is an IEEE 488.2 binary block ('#<n><len><data>', optionally
        after a header) and return the data bytes."""
        self.on_raw_command(command)
        self._write(command)
        return self._read_block()

    def on_raw_command(self, command: str) -> None:
        """Hook: a raw command may change state a driver caches."""

    # ------------------------------------------------------------ introspection
    @classmethod
    def exposed_method_names(cls) -> list[str]:
        return sorted(n for n, f in inspect.getmembers(cls, inspect.isfunction)
                      if getattr(f, "_exposed", False))

    def exposed_methods(self) -> dict:
        return {n: getattr(self, n) for n in self.exposed_method_names()}

    def status(self) -> dict:
        return {"name": self.name, "driver": self.driver_name, "resource": self.resource,
                "description": self.description, "connected": self.connected, "idn": self.idn_string,
                "connected_since": self.connected_since, "last_error": self.last_error,
                "stats": dict(self.stats)}
