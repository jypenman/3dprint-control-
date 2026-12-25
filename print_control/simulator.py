"""A pretend Adventurer 3 that speaks the same TCP commands, for testing.

It "prints" a G-code file by advancing a byte counter through it at a set
speed, keeps track of the head position from the G-code, and answers M27,
M114, M119, M25/M24/M26, M28/M29 (packet or raw upload), M23 and M661.

Knobs that model the things we are unsure about on the real printer:
* readahead: M27 reports this many bytes MORE than actually executed.
* park_on_pause: on M25 the head moves aside and the bed drops 10 mm
  (M114 then reports the park position, not where printing stopped).
"""
from __future__ import annotations

import socket
import struct
import threading
import time
import zlib
from typing import Dict, Optional

from .gcode import Program
from .gx import load_any


class SimulatedPrinter:
    def __init__(self, host="127.0.0.1", port=0, bytes_per_sec=20000.0,
                 readahead=0, park_on_pause=True):
        self.files: Dict[str, bytes] = {}
        self.job: Optional[str] = None
        self.prog: Optional[Program] = None
        self.gstart = 0
        self.byte = 0.0
        self.status = "READY"
        self.bps = bytes_per_sec
        self.readahead = readahead
        self.park_on_pause = park_on_pause
        self.park = None
        self.log = []
        self._lock = threading.Lock()
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((host, port))
        self._srv.listen(4)
        self.address = self._srv.getsockname()
        self._stop = False
        self._last = time.time()
        threading.Thread(target=self._serve, daemon=True).start()

    # -- job model -----------------------------------------------------
    def load_and_start(self, name: str, data: bytes) -> None:
        self.files[name] = data
        self._start(name)

    def _start(self, name: str) -> None:
        data = self.files[name]
        text, self.gstart, _ = load_any(data)
        self.prog = Program.from_text(text)
        self.job, self.byte, self.status = name, float(self.gstart), "BUILDING_FROM_SD"
        self._last = time.time()

    def _tick(self) -> None:
        now = time.time()
        if self.status == "BUILDING_FROM_SD":
            self.byte = min(self.byte + (now - self._last) * self.bps, len(self.files[self.job]))
            if self.byte >= len(self.files[self.job]):
                self.status = "BUILDING_COMPLETED"
        self._last = now

    def executed_line(self) -> int:
        return self.prog.line_at_offset(int(self.byte) - self.gstart)

    def head(self):
        if self.park:
            return self.park
        st = self.prog.states[self.executed_line()]
        return st.x, st.y, st.z

    # -- network -------------------------------------------------------
    def close(self):
        self._stop = True
        self._srv.close()

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn: socket.socket):
        buf = b""
        f = conn.makefile("rb")
        try:
            while True:
                line = f.readline()
                if not line:
                    return
                cmd = line.decode().strip()
                if not cmd.startswith("~"):
                    continue
                with self._lock:
                    self._tick()
                    reply = self._handle(cmd[1:], f, conn)
                conn.sendall(reply.encode())
        except (ConnectionError, OSError):
            return

    def _handle(self, cmd: str, f, conn) -> str:
        self.log.append(cmd)
        word = cmd.split()[0]
        if word == "M601":
            return "CMD M601 Received.\r\nControl Success V2.1.\r\nok\r\n"
        if word == "M602":
            return "CMD M602 Received.\r\nControl Release.\r\nok\r\n"
        if word == "M27":
            if self.job is None:
                return "CMD M27 Received.\r\nSD printing byte 0/0\r\nok\r\n"
            total = len(self.files[self.job])
            rep = min(int(self.byte) + self.readahead, total)
            lay = self.prog.layer_of_line(self.executed_line()) + 1
            return (f"CMD M27 Received.\r\nSD printing byte {rep}/{total}\r\n"
                    f"Layer: {lay}/{len(self.prog.layers)}\r\nok\r\n")
        if word == "M114":
            x, y, z = self.head() if self.prog else (0, 0, 0)
            return f"CMD M114 Received.\r\nX:{x:.3f} Y:{y:.3f} Z:{z:.3f} A:0 B:0\r\nok\r\n"
        if word == "M119":
            return (f"CMD M119 Received.\r\nEndstop: X-max:1 Y-max:1 Z-min:0\r\n"
                    f"MachineStatus: {self.status}\r\nMoveMode: READY\r\n"
                    f"CurrentFile: {self.job or ''}\r\nok\r\n")
        if word == "M25":
            if self.status == "BUILDING_FROM_SD":
                self.status = "PAUSED"
                if self.park_on_pause:
                    x, y, z = self.head()
                    self.park = (75.0, 75.0, z + 10.0)
            return "CMD M25 Received.\r\nok\r\n"
        if word == "M24":
            if self.status == "PAUSED":
                self.status, self.park = "BUILDING_FROM_SD", None
                self._last = time.time()
            return "CMD M24 Received.\r\nok\r\n"
        if word == "M26":
            self.status, self.job = "READY", None
            return "CMD M26 Received.\r\nok\r\n"
        if word == "M661":
            return "CMD M661 Received.\r\nok\r\n" + "::".join("/user/" + n for n in self.files) + "\r\n"
        if word == "M28":
            _, size, path = cmd.split(maxsplit=2)
            size = int(size)
            name = path.split("/")[-1]
            conn.sendall(f"CMD M28 Received.\r\nWriting to file: {path}\r\nok\r\n".encode())
            data = self._receive(f, conn, size)
            self.files[name] = data
            self._pending = name
            return ""
        if word == "M29":
            return "CMD M29 Received.\r\nDone saving file.\r\nok\r\n"
        if word == "M23":
            name = cmd.split(maxsplit=1)[1].split("/")[-1]
            if self.status in ("BUILDING_FROM_SD", "PAUSED"):
                return "CMD M23 Received.\r\nError: printer busy\r\n"
            self._start(name)
            return (f"CMD M23 Received.\r\nFile opened: {name} Size: {len(self.files[name])}\r\n"
                    "File selected\r\nok\r\n")
        return f"CMD {word} Received.\r\nok\r\n"

    def _receive(self, f, conn, size: int) -> bytes:
        """Accept either FlashPrint-style packets or raw bytes."""
        peek = f.peek(4)[:4] if hasattr(f, "peek") else b""
        if len(peek) == 4 and struct.unpack(">I", peek)[0] == 0x5A5AA5A5:
            out = b""
            n = 0
            while len(out) < size:
                hdr = f.read(16)
                magic, cnt, ln, crc = struct.unpack(">IIII", hdr)
                body = f.read(4096)[:ln]
                if zlib.crc32(body) & 0xFFFFFFFF != crc or cnt != n:
                    raise IOError("bad packet")
                out += body
                conn.sendall(f"Send data: 4112 bytes\r\nN{n:04d} ok.\r\n".encode())
                n += 1
            return out
        return f.read(size)
