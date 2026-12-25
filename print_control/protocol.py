"""Talking to a FlashForge Adventurer 3 over the network (TCP port 8899).

Based on community write-ups (Parallel-7 flashforge-api-docs, take4-blue,
Slugger2k/FlashForgePrinterApi), not on FlashForge documentation, and not
yet tried against a real printer.  Commands are text lines starting with "~"
and ending in CRLF; replies end with a line "ok".

Nothing in this module runs on its own.  Every command that changes what
the printer does (pause, stop, upload, start) goes through `_control`, which
refuses unless the client was created with allow_control=True.
"""
from __future__ import annotations

import re
import socket
import struct
import time
import zlib
from dataclasses import dataclass
from typing import Callable, Optional

PORT = 8899
PACKET_MAGIC = 0x5A5AA5A5
CHUNK = 4096


@dataclass
class Progress:
    byte: int
    total: int
    layer: Optional[int] = None
    layers: Optional[int] = None


@dataclass
class Position:
    x: float
    y: float
    z: float


def parse_m27(text: str) -> Progress:
    m = re.search(r"SD printing byte\s+(\d+)\s*/\s*(\d+)", text)
    if not m:
        raise ValueError(f"no byte count in M27 reply: {text!r}")
    lay = re.search(r"Layer:\s*(\d+)\s*/\s*(\d+)", text)
    return Progress(int(m.group(1)), int(m.group(2)),
                    int(lay.group(1)) if lay else None, int(lay.group(2)) if lay else None)


def parse_m114(text: str) -> Position:
    vals = dict(re.findall(r"([XYZ]):\s*([-\d.]+)", text))
    return Position(float(vals["X"]), float(vals["Y"]), float(vals["Z"]))


def parse_status(text: str) -> str:
    m = re.search(r"MachineStatus:\s*(\w+)", text)
    return m.group(1) if m else "UNKNOWN"


def packetize(data: bytes):
    """Split a file into FlashPrint-style upload packets.

    Each packet: 16-byte header (magic, counter, payload length, CRC32 of the
    payload, all big-endian) + 4096 bytes of payload padded with zeros.  Two
    sources agree on 4096 + 16 = 4112 bytes; byte order and what the CRC
    covers are GUESSES to check against a capture of FlashPrint's traffic.
    """
    for n, i in enumerate(range(0, len(data), CHUNK)):
        part = data[i:i + CHUNK]
        hdr = struct.pack(">IIII", PACKET_MAGIC, n, len(part), zlib.crc32(part) & 0xFFFFFFFF)
        yield hdr + part.ljust(CHUNK, b"\x00")


class FlashForgeClient:
    def __init__(self, host: str, port: int = PORT, timeout: float = 5.0,
                 allow_control: bool = False, log: Callable[[str], None] = lambda s: None):
        self.host, self.port, self.timeout = host, port, timeout
        self.allow_control = allow_control
        self.log = log
        self.sock: Optional[socket.socket] = None
        self._buf = b""

    # -- connection ----------------------------------------------------
    def connect(self) -> str:
        self.sock = socket.create_connection((self.host, self.port), self.timeout)
        return self.command("M601 S1")

    def close(self) -> None:
        if self.sock:
            try:
                self.command("M602")
            finally:
                self.sock.close()
                self.sock = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    def _readline(self) -> str:
        while b"\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("printer closed the connection")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("utf-8", "replace").rstrip("\r")

    def command(self, cmd: str) -> str:
        self.log(f">> ~{cmd}")
        self.sock.sendall(f"~{cmd}\r\n".encode())
        lines = []
        while True:
            line = self._readline()
            lines.append(line)
            if line.strip() in ("ok", "ok.") or line.strip().endswith(" ok") or \
                    line.startswith("Error") or "File Is Not Aviable" in line:
                break
        reply = "\n".join(lines)
        self.log(f"<< {reply}")
        return reply

    # -- read-only queries ---------------------------------------------
    def progress(self) -> Progress:
        return parse_m27(self.command("M27"))

    def position(self) -> Position:
        return parse_m114(self.command("M114"))

    def status(self) -> str:
        return parse_status(self.command("M119"))

    # -- commands that change the printer ------------------------------
    def _control(self, cmd: str) -> str:
        if not self.allow_control:
            raise PermissionError(f"refusing to send {cmd}: client is read-only "
                                  "(create it with allow_control=True)")
        return self.command(cmd)

    def pause(self) -> str:
        return self._control("M25")

    def resume(self) -> str:
        return self._control("M24")

    def stop(self) -> str:
        return self._control("M26")

    def upload(self, name: str, data: bytes, framing: str = "packets") -> str:
        """Upload a file to 0:/user/<name>.  framing: "packets" or "raw"."""
        reply = self._control(f"M28 {len(data)} 0:/user/{name}")
        if "Error" in reply:
            raise IOError(reply)
        if framing == "packets":
            for pkt in packetize(data):
                self.sock.sendall(pkt)
                self._readline()  # e.g. "Send data: 4112 bytes"
                self._readline()  # e.g. "N0000 ok."
        else:
            self.sock.sendall(data)
        reply = self.command("M29")
        if "Not Aviable" in reply or "Error" in reply:
            raise IOError(f"upload failed: {reply}")
        return reply

    def start(self, name: str) -> str:
        return self._control(f"M23 0:/user/{name}")


# ----------------------------------------------------------------------
def pause_at_next_layer(client: FlashForgeClient, layer_offsets, gcode_start: int = 0,
                        readahead: int = 0, poll: float = 0.25, timeout: float = 600.0):
    """Answer to "how would the tool know where to pause?".

    The tool has the same file the printer is running, so it knows the byte
    offset where every layer begins.  It polls M27 and sends M25 (pause) as
    soon as the printer's byte counter passes the start of the next layer.
    The pause then lands just after a layer change, and the merged job can
    restart cleanly from the start of that layer.

    layer_offsets: byte offsets (in the G-code) where each layer starts.
    readahead: how many bytes the printer's counter runs ahead of what it
    has really printed (unknown for the Adventurer 3; measure it in the
    first real test).  The pause waits until even the lagging, really
    printed position has passed the layer start.
    Returns (progress_before_pause, progress_after_pause).
    """
    first = client.progress()
    here = first.byte - gcode_start - readahead
    nxt = next((o for o in layer_offsets if o > here), None)
    if nxt is None:
        raise RuntimeError("the print is already on its last layer")
    t0 = time.time()
    while True:
        p = client.progress()
        if p.byte - gcode_start - readahead >= nxt:
            client.pause()
            break
        if time.time() - t0 > timeout:
            raise TimeoutError("layer change did not come in time")
        time.sleep(poll)
    time.sleep(0.5)
    return p, client.progress()
