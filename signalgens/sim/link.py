"""An emulated VISA resource: what a driver talks to instead of pyvisa, with an instrument
emulator behind it.  The simulators (signalgens.sim) and the tests use it.

An emulator is any object with `handle(command: bytes) -> bytes | str | None`: it gets each
message as written (text commands, or a binary upload such as Siglent's WVDT) and returns the
reply, if the message was a query.  The resource queues replies and serves query / read /
read_raw / read_bytes from them, as a socket would.
"""
from __future__ import annotations

import time

from pyvisa.constants import StatusCode
from pyvisa.errors import VisaIOError


class Unplugged(OSError):
    """The emulated link is down (emulator.unplugged = True)."""


class EmulatedResource:
    """Looks enough like a pyvisa MessageBasedResource for the drivers here."""

    def __init__(self, emulator, latency: float = 0.0):
        self.emulator = emulator
        self.latency = latency
        self.timeout = 5000
        self.read_termination = "\n"
        self.write_termination = "\n"
        self.encoding = "latin-1"
        self.chunk_size = 1 << 20
        self.sent: list[str] = []          # every message, decoded (binary uploads shortened)
        self._out = bytearray()
        self.closed = False

    # --- writing -----------------------------------------------------------------------
    def _check(self) -> None:
        if self.closed:
            raise Unplugged("emulated link closed")
        if getattr(self.emulator, "unplugged", False):
            raise Unplugged("emulated instrument unplugged")

    def write_raw(self, data: bytes) -> int:
        self._check()
        if self.latency:
            time.sleep(self.latency)
        text = data.decode("latin-1")
        self.sent.append(text if len(text) < 200 else f"{text[:120]}...<{len(data)} bytes>")
        for message in self._split(bytes(data)):
            reply = self.emulator.handle(message)
            if reply is not None:
                if isinstance(reply, str):
                    reply = reply.encode("latin-1")
                self._out += reply if reply.endswith(b"\n") else reply + b"\n"
        return len(data)

    def _split(self, data: bytes) -> list[bytes]:
        """A text message may end with the termination; a binary upload carries its own bytes."""
        term = self.write_termination.encode()
        if self.emulator_takes_binary(data):
            return [data[:-len(term)] if term and data.endswith(term) else data]
        return [m for m in data.split(term) if m.strip()] if term else [data]

    def emulator_takes_binary(self, data: bytes) -> bool:
        check = getattr(self.emulator, "is_binary", None)
        return bool(check and check(data))

    def write(self, message: str, termination: str | None = None, encoding: str | None = None) -> int:
        term = self.write_termination if termination is None else termination
        if term and not message.endswith(term):
            message += term
        return self.write_raw(message.encode(encoding or self.encoding))

    # --- reading -----------------------------------------------------------------------
    def _need(self, n: int = 1) -> None:
        self._check()
        if len(self._out) < n:
            raise VisaIOError(StatusCode.error_timeout)

    def read_bytes(self, count: int, **_) -> bytes:
        self._need(count)
        data = bytes(self._out[:count])
        del self._out[:count]
        return data

    def read_raw(self, size: int | None = None) -> bytes:
        self._need()
        i = self._out.find(b"\n")
        end = len(self._out) if i < 0 else i + 1
        data = bytes(self._out[:end])
        del self._out[:end]
        return data

    def read(self, termination: str | None = None, encoding: str | None = None) -> str:
        text = self.read_raw().decode(encoding or self.encoding)
        term = self.read_termination if termination is None else termination
        return text[:-len(term)] if term and text.endswith(term) else text

    def query(self, message: str, delay: float | None = None) -> str:
        self.write(message)
        return self.read()

    def clear(self) -> None:
        self._out.clear()

    def close(self) -> None:
        self.closed = True

    @property
    def pending(self) -> bytes:
        """Reply bytes not read yet (tests)."""
        return bytes(self._out)
