"""G-code parsing and a small machine-state interpreter.

Everything here is pure text processing: no printer is touched.

Key ideas
---------
* Each line keeps its *byte offset* in the G-code payload, so a byte count
  reported by the printer (M27 "SD printing byte X/Y") can be mapped back to
  an exact line.
* An interpreter walks the lines and records the machine state *before* each
  line (position, extruder, feedrate, modes, temperatures, fan).  That lets
  us restart a job from any line: we know where the head was, how much
  filament had been pushed, what the temperatures were, and so on.
* Layers are found from extrusion moves: every extruding move belongs to the
  layer at the current Z.  A layer "starts" right after the last extruding
  move of the layer below it, so the retract / Z change / travel that leads
  into a layer belongs to that layer.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Tuple

# Commands we treat as motion.
MOTION = {"G0", "G1"}
# Homing / machine-setup commands that must never be copied from the body of
# the add-on file into the merged job (the merged job has its own preamble).
HOMING = {"G28", "G161", "G162", "M132"}

_WORD = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")


@dataclass
class Line:
    index: int            # 0-based line number
    offset: int           # byte offset of the start of the line in the payload
    raw: str              # line text without the newline
    cmd: Optional[str]    # e.g. "G1", "M104", or None for blank/comment lines
    params: Dict[str, float]
    comment: str


def parse_line(index: int, offset: int, raw: str) -> Line:
    code, _, comment = raw.partition(";")
    code = code.strip()
    cmd = None
    params: Dict[str, float] = {}
    if code:
        words = _WORD.findall(code)
        if words:
            letter, num = words[0]
            letter = letter.upper()
            if letter in "GMT":
                # "G1", "G01" -> "G1"; "M104" -> "M104"; "T0" -> "T0"
                cmd = f"{letter}{int(float(num))}"
                for k, v in words[1:]:
                    params[k.upper()] = float(v)
    return Line(index, offset, raw, cmd, params, comment.strip())


def parse(text: str) -> List[Line]:
    """Split G-code text into Line objects that remember their byte offsets."""
    lines: List[Line] = []
    offset = 0
    for i, piece in enumerate(text.split("\n")):
        # `piece` may end in "\r" (Windows line endings); the byte count keeps
        # it so offsets match the file the printer reads.
        lines.append(parse_line(i, offset, piece.rstrip("\r")))
        offset += len(piece.encode("utf-8")) + 1
    return lines


@dataclass
class State:
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    e: float = 0.0           # logical extruder position as the file sees it
    f: float = 1800.0        # last feedrate (mm/min)
    absolute: bool = True    # G90 / G91
    e_absolute: bool = True  # M82 / M83
    nozzle_temp: float = 0.0
    bed_temp: float = 0.0
    fan: float = 0.0         # 0..255

    def copy(self) -> "State":
        return replace(self)


@dataclass
class Move:
    """One G0/G1 line, with where it started and ended."""
    line: int
    x0: float
    y0: float
    z0: float
    x1: float
    y1: float
    z1: float
    de: float      # filament pushed by this move (negative = retract)
    f: float

    @property
    def extruding(self) -> bool:
        return self.de > 1e-6 and (abs(self.x1 - self.x0) > 1e-6 or abs(self.y1 - self.y0) > 1e-6)

    @property
    def xy_length(self) -> float:
        return math.hypot(self.x1 - self.x0, self.y1 - self.y0)


def step(state: State, line: Line) -> Tuple[State, Optional[Move]]:
    """Apply one line to a copy of the state.  Returns (new_state, move)."""
    s = state.copy()
    p = line.params
    c = line.cmd
    move = None
    if c in MOTION:
        x0, y0, z0, e0 = s.x, s.y, s.z, s.e
        if s.absolute:
            s.x = p.get("X", s.x)
            s.y = p.get("Y", s.y)
            s.z = p.get("Z", s.z)
        else:
            s.x += p.get("X", 0.0)
            s.y += p.get("Y", 0.0)
            s.z += p.get("Z", 0.0)
        if "E" in p:
            s.e = p["E"] if s.e_absolute else s.e + p["E"]
        if "F" in p:
            s.f = p["F"]
        move = Move(line.index, x0, y0, z0, s.x, s.y, s.z, s.e - e0, s.f)
    elif c == "G90":
        s.absolute = True
    elif c == "G91":
        s.absolute = False
    elif c == "M82":
        s.e_absolute = True
    elif c == "M83":
        s.e_absolute = False
    elif c == "G92":
        for k in ("X", "Y", "Z", "E"):
            if k in p:
                setattr(s, k.lower(), p[k])
        if not p:  # bare G92 zeroes everything
            s.x = s.y = s.z = s.e = 0.0
    elif c in ("M104", "M109"):
        if "S" in p:
            s.nozzle_temp = p["S"]
    elif c in ("M140", "M190"):
        if "S" in p:
            s.bed_temp = p["S"]
    elif c == "M106":
        s.fan = p.get("S", 255.0)
    elif c == "M107":
        s.fan = 0.0
    return s, move


@dataclass
class Layer:
    z: float
    start: int          # first line index that belongs to this layer
    end: int            # one past the last line index of this layer
    first_extrusion: int


@dataclass
class Program:
    """A parsed G-code program with per-line states, moves and layers."""
    text: str
    lines: List[Line]
    states: List[State]                  # state BEFORE each line
    final_state: State
    moves: Dict[int, Move] = field(default_factory=dict)
    layers: List[Layer] = field(default_factory=list)
    body_end: int = 0                    # first line of the end G-code

    @classmethod
    def from_text(cls, text: str) -> "Program":
        lines = parse(text)
        state = State()
        states: List[State] = []
        moves: Dict[int, Move] = {}
        for ln in lines:
            states.append(state)
            state, mv = step(state, ln)
            if mv is not None:
                moves[ln.index] = mv
        prog = cls(text, lines, states, state, moves)
        prog._find_layers()
        return prog

    # ------------------------------------------------------------------
    def _find_layers(self) -> None:
        # Group extruding moves by Z.  A new layer begins whenever an
        # extruding move happens at a Z higher than the current layer's Z.
        # (Z-hops lower again before extruding, so they do not start layers.)
        groups: List[Tuple[float, int, int]] = []  # (z, first_ext, last_ext)
        for idx in sorted(self.moves):
            mv = self.moves[idx]
            if not mv.extruding:
                continue
            z = round(mv.z1, 4)
            if groups and abs(groups[-1][0] - z) < 1e-4:
                groups[-1] = (groups[-1][0], groups[-1][1], idx)
            elif groups and z < groups[-1][0] - 1e-4:
                # Extrusion below the current layer (rare: e.g. sequential
                # printing).  Treat as part of the current layer.
                groups[-1] = (groups[-1][0], groups[-1][1], idx)
            else:
                groups.append((z, idx, idx))
        if not groups:
            self.body_end = len(self.lines)
            return
        layers: List[Layer] = []
        for i, (z, first, last) in enumerate(groups):
            if i == 0:
                start = self._lead_in_start(first)
            else:
                start = groups[i - 1][2] + 1
            layers.append(Layer(z, start, last + 1, first))
        # The lines between one layer's last extrusion and the next layer's
        # start are already covered because start = previous last + 1.
        # Extend each layer's end to the next layer's start.
        for i in range(len(layers) - 1):
            layers[i].end = layers[i + 1].start
        self.body_end = layers[-1].end
        self.layers = layers

    def _lead_in_start(self, first_ext: int) -> int:
        """First layer: start at the move that set Z to the first-layer Z."""
        z = self.moves[first_ext].z1
        i = first_ext - 1
        while i >= 0:
            mv = self.moves.get(i)
            if mv is not None and abs(mv.z1 - mv.z0) > 1e-6:
                return i if abs(mv.z1 - z) < 1e-4 else i + 1
            if self.lines[i].cmd in HOMING:
                return i + 1
            i -= 1
        return 0

    # ------------------------------------------------------------------
    def line_at_offset(self, offset: int) -> int:
        """Index of the line that contains byte `offset` of the payload."""
        lo, hi = 0, len(self.lines) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.lines[mid].offset <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def layer_of_line(self, index: int) -> int:
        """Index into self.layers of the layer containing line `index`."""
        for i, layer in enumerate(self.layers):
            if layer.start <= index < layer.end:
                return i
        if self.layers and index < self.layers[0].start:
            return 0
        return len(self.layers) - 1

    def layer_heights(self) -> List[float]:
        return [l.z for l in self.layers]

    def extrusion_points(self, max_z: Optional[float] = None, min_z: float = -1e9):
        """(x, y) end points of every extruding move with min_z <= z <= max_z."""
        pts = []
        for mv in self.moves.values():
            if not mv.extruding:
                continue
            if max_z is not None and mv.z1 > max_z + 1e-6:
                continue
            if mv.z1 < min_z - 1e-6:
                continue
            pts.append((mv.x0, mv.y0))
            pts.append((mv.x1, mv.y1))
        return pts

    def max_z(self) -> float:
        return self.layers[-1].z if self.layers else 0.0


def fmt(v: float, digits: int = 3) -> str:
    """Format a number the way slicers do: no trailing zeros."""
    s = f"{v:.{digits}f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "", "-") else s
