"""Build one G-code job that adds new parts to a print that was paused.

The plan, in plain words (picture a bricklayer who stopped a wall halfway):

1. PRE-PHASE.  Print the new parts from the bed up to just below the height
   where the paused part stopped.  While the nozzle is lower than the paused
   part, the print head must stay out of the "no-go zone" around it, so every
   travel move is bent around that zone, and new parts that would put the
   head inside it are refused.
2. INTERLEAVE.  From the paused layer on, print every part together, one
   layer at a time: the paused part's layer, then the new parts' layer at the
   same height, then up one layer.
3. END.  The original job's end G-code (heaters off, park).

Every motion line is re-written with absolute X/Y/Z and an absolute E that
runs continuously through the whole merged job, so the two source files can
use any E style (absolute or relative) without confusing each other.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from shapely.geometry import LineString, Point

from .gcode import HOMING, MOTION, Program, State, fmt
from .geometry import Bed, HeadBox, TravelRouter, footprint, no_go_zone, segment_hits

# Non-motion commands copied from a source body into the merged file.
PASS_THROUGH = {"M104", "M106", "M107", "M140", "M109", "M190", "M6", "M7", "M108", "M117"}

DEFAULT_PREAMBLE = """\
; ---- printmerge preamble (Adventurer 3, UNVERIFIED: test on an empty bed first) ----
M140 S{bed} T0          ; bed heater back on (FlashForge syntax)
M104 S{nozzle} T0       ; nozzle heater back on
G90                     ; absolute positions
G92 Z{z_now} E0         ; tell the firmware where Z is. We do NOT home Z: on some
                        ; printers homing Z lifts the bed into the nozzle, which
                        ; would crash the paused part into the head.
G1 Z{safe_z} F420       ; open the gap so the nozzle is above the paused part
G28 X Y                 ; home X and Y only, at the safe height
M7 T0                   ; wait for the bed (FlashForge)
M6 T0                   ; wait for the nozzle (FlashForge)
M106 S0
; ---- end preamble ----"""


@dataclass
class MergeOptions:
    head: HeadBox = field(default_factory=HeadBox)
    bed: Bed = field(default_factory=Bed)
    max_existing_height: float = 40.0  # refuse once the paused part is taller than this (mm)
    part_gap: float = 2.0              # minimum gap between new parts and the paused part (mm)
    travel_margin: float = 1.0         # how far detours stay outside the no-go zone (mm)
    safe_clearance: float = 5.0        # nozzle height above the paused part when crossing it (mm)
    z_hop: float = 0.4
    retract: float = 1.0               # mm of filament pulled back on each switch
    retract_f: float = 1800.0
    prime: float = 2.0                 # extra filament pushed before the first new layer (mm)
    travel_f: float = 4800.0
    z_f: float = 420.0                 # FlashForge Z moves are slow
    layer_tol: float = 0.011
    extrusion_width: float = 0.45
    resume_mode: str = "layer_start"   # or "exact"
    preamble: str = DEFAULT_PREAMBLE
    z_now: Optional[float] = None      # Z the printer reports after stopping (defaults to resume Z)


@dataclass
class MergeReport:
    ok: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    resume_line: int = 0
    resume_layer: int = 0
    resume_z: float = 0.0
    pre_layers: int = 0
    interleaved_layers: int = 0
    reroutes: List[List[Tuple[float, float]]] = field(default_factory=list)
    extra_travel_mm: float = 0.0
    pre_phase_seconds: float = 0.0
    total_seconds: float = 0.0
    existing_outline: object = None
    zone: object = None
    dropped_commands: Dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        out = []
        if not self.ok:
            out.append("REFUSED:")
            out += [f"  - {e}" for e in self.errors]
        else:
            out.append(f"Resume at layer {self.resume_layer} (Z {self.resume_z:.2f} mm), "
                       f"original line {self.resume_line}")
            out.append(f"New parts below the paused height: {self.pre_layers} layers, "
                       f"about {self.pre_phase_seconds/60:.0f} min while the paused part waits")
            out.append(f"Layers printed together after that: {self.interleaved_layers}")
            out.append(f"Travel moves bent around the no-go zone: {len(self.reroutes)} "
                       f"(+{self.extra_travel_mm:.0f} mm of travel)")
            out.append(f"Rough total time (no acceleration, so real prints take longer): "
                       f"{self.total_seconds/60:.0f} min")
        for w in self.warnings:
            out.append(f"Warning: {w}")
        return "\n".join(out)


# ----------------------------------------------------------------------
def locate_resume(orig: Program, reported_bytes: int, reported_total: int,
                  gcode_start: int, file_size: int, backup_bytes: int = 0):
    """Map the printer's M27 byte count to a line of the original G-code.

    The printer counts bytes of the file it is reading.  We do not know yet
    whether the Adventurer 3 counts from the start of the .gx file (header
    included) or from the start of the G-code, so we decide by comparing the
    reported total with both sizes.  `backup_bytes` moves the point earlier,
    to allow for firmware that reads ahead of what it has printed.
    Returns (line_index, note).
    """
    payload_size = file_size - gcode_start
    if reported_total == file_size:
        offset, note = reported_bytes - gcode_start, "count includes the .gx header"
    elif reported_total == payload_size:
        offset, note = reported_bytes, "count starts at the G-code"
    else:
        offset = reported_bytes - gcode_start if gcode_start else reported_bytes
        note = (f"printer reports total {reported_total} but file is {file_size} "
                f"(G-code {payload_size}); is this the same file that is printing?")
    offset = max(0, offset - backup_bytes)
    return orig.line_at_offset(offset), note


# ----------------------------------------------------------------------
class _Writer:
    """Emits G-code and tracks what the printer is doing."""

    def __init__(self, opts: MergeOptions):
        self.o = opts
        self.out: List[str] = []
        self.x = self.y = 0.0
        self.z = 0.0
        self.e = 0.0
        self.f = None
        self.fan = 0.0
        self.nozzle = None
        self.seconds = 0.0

    def raw(self, text: str) -> None:
        self.out.append(text)

    def move(self, x=None, y=None, z=None, de=0.0, f=None, comment="") -> None:
        words = ["G1"]
        nx = self.x if x is None else x
        ny = self.y if y is None else y
        nz = self.z if z is None else z
        if abs(nx - self.x) > 1e-6 or x is not None and not self.out_has_xy:
            words.append(f"X{fmt(nx)}")
        if abs(ny - self.y) > 1e-6 or y is not None and not self.out_has_xy:
            words.append(f"Y{fmt(ny)}")
        if abs(nz - self.z) > 1e-6:
            words.append(f"Z{fmt(nz)}")
        if abs(de) > 1e-7:
            self.e += de
            words.append(f"E{fmt(self.e, 5)}")
        if f is not None and f != self.f:
            words.append(f"F{fmt(f, 0)}")
            self.f = f
        if len(words) == 1:
            return
        dist = math.sqrt((nx - self.x) ** 2 + (ny - self.y) ** 2 + (nz - self.z) ** 2)
        if dist < 1e-9:
            dist = abs(de)
        self.seconds += dist / max((self.f or 1800.0) / 60.0, 0.1)
        self.x, self.y, self.z = nx, ny, nz
        self.out_has_xy = True
        line = " ".join(words)
        self.out.append(f"{line} ; {comment}" if comment else line)

    out_has_xy = False


# ----------------------------------------------------------------------
def merge(orig: Program, add: Program, resume_line: int,
          opts: Optional[MergeOptions] = None) -> Tuple[str, MergeReport]:
    o = opts or MergeOptions()
    rep = MergeReport(ok=True)

    if not orig.layers or not add.layers:
        rep.ok = False
        rep.errors.append("one of the files has no printable layers")
        return "", rep

    # -- where we resume ------------------------------------------------
    L = orig.layer_of_line(resume_line)
    layer = orig.layers[L]
    z_top = layer.z
    if o.resume_mode == "layer_start":
        start_line = layer.start
        if resume_line > layer.first_extrusion:
            done = _fraction_done(orig, L, resume_line)
            rep.warnings.append(
                f"about {done:.0%} of layer {L} was already printed before the pause; "
                "that part of the layer is printed again (small bump). "
                "Pausing at a layer change avoids this.")
    else:
        start_line = max(resume_line, layer.start)
    rep.resume_line, rep.resume_layer, rep.resume_z = start_line, L, z_top

    # -- rules ---------------------------------------------------------
    if z_top > o.max_existing_height + 1e-6:
        rep.ok = False
        rep.errors.append(
            f"the paused part is already {z_top:.1f} mm tall; adding parts is only allowed "
            f"up to {o.max_existing_height:.1f} mm")

    existing_pts = orig.extrusion_points(max_z=z_top)
    outline = footprint(existing_pts, o.extrusion_width)
    zone = no_go_zone(outline, o.head)
    rep.existing_outline, rep.zone = outline, zone

    _check_layers(orig, add, L, o, rep)
    _check_placement(add, outline, zone, z_top, o, rep)
    if not rep.ok:
        return "", rep

    if z_top > 15:
        rep.warnings.append(
            f"the paused part is {z_top:.0f} mm tall; the new parts' lower layers take a while, "
            "and the paused part's top cools meanwhile, so expect a visible, weaker seam there")

    # -- write ---------------------------------------------------------
    try:
        return _write(orig, add, L, start_line, z_top, zone, o, rep)
    except ValueError as exc:  # e.g. a travel end point inside the no-go zone
        rep.ok = False
        rep.errors.append(str(exc))
        return "", rep


def _write(orig, add, L, start_line, z_top, zone, o, rep):
    layer = orig.layers[L]
    w = _Writer(o)
    router = TravelRouter(zone, o.travel_margin)
    s0 = orig.states[start_line]
    nozzle = s0.nozzle_temp or 210
    bed = s0.bed_temp or 50
    z_now = o.z_now if o.z_now is not None else z_top
    safe_z = z_top + o.safe_clearance
    w.raw(f"; printmerge: original resumes at line {start_line}, layer {L}, Z {z_top:.3f}")
    w.raw(o.preamble.format(nozzle=fmt(nozzle, 0), bed=fmt(bed, 0),
                            z_now=fmt(z_now), safe_z=fmt(safe_z)))
    w.z, w.e, w.nozzle, w.f = safe_z, 0.0, nozzle, None
    w.x, w.y = o.bed.xmax, o.bed.ymax  # unknown after homing; first travel sets both
    w.out_has_xy = False
    tallest = z_top  # tallest thing on the bed so far

    add_layers = add.layers
    pre = [i for i, l in enumerate(add_layers) if l.z < z_top - o.layer_tol]
    rest = [i for i, l in enumerate(add_layers) if l.z >= z_top - o.layer_tol]
    rep.pre_layers = len(pre)

    current = None  # which source the printer last printed: "orig" / "add"

    # PRE-PHASE: new parts up to just below the paused height
    for n, i in enumerate(pre):
        lay = add_layers[i]
        if current != "add":
            _transition(w, add, lay.first_extrusion, add.layers[i].start, tallest, o,
                        router=router, prime=o.prime, rep=rep)
            _emit(w, add, lay.first_extrusion, lay.end, router, rep, o, source="add")
        else:
            _emit(w, add, lay.start, lay.end, router, rep, o, source="add")
        current = "add"
    rep.pre_phase_seconds = w.seconds

    # INTERLEAVE: all parts together, one layer at a time
    w.raw(f"; ---- printmerge: all parts together from Z {z_top:.3f} ----")
    add_by_z = {round(add_layers[i].z, 3): i for i in rest}
    orig_idx = list(range(L, len(orig.layers)))
    zs = sorted({round(orig.layers[j].z, 3) for j in orig_idx} | set(add_by_z))
    orig_by_z = {round(orig.layers[j].z, 3): j for j in orig_idx}
    first_orig = True
    for z in zs:
        if z in orig_by_z:
            j = orig_by_z[z]
            lay = orig.layers[j]
            seg_start = start_line if first_orig else lay.start
            if current != "orig":
                target = seg_start if (first_orig and o.resume_mode == "exact"
                                       and seg_start > lay.first_extrusion) else lay.first_extrusion
                _transition(w, orig, target, seg_start, tallest, o, rep=rep)
                _emit(w, orig, target, lay.end, None, rep, o, source="orig")
            else:
                _emit(w, orig, seg_start, lay.end, None, rep, o, source="orig")
            current = "orig"
            first_orig = False
            tallest = max(tallest, z)
            rep.interleaved_layers += 1
        if z in add_by_z:
            i = add_by_z[z]
            lay = add_layers[i]
            if current != "add":
                _transition(w, add, lay.first_extrusion, lay.start, tallest, o, rep=rep)
                _emit(w, add, lay.first_extrusion, lay.end, None, rep, o, source="add")
            else:
                _emit(w, add, lay.start, lay.end, None, rep, o, source="add")
            current = "add"
            tallest = max(tallest, z)
            if z not in orig_by_z:
                rep.interleaved_layers += 1

    # END: the original job's own end G-code, as written
    w.raw("; ---- printmerge: original end G-code ----")
    for ln in orig.lines[orig.body_end:]:
        if ln.raw.strip():
            w.raw(ln.raw)
    rep.total_seconds = w.seconds
    return "\n".join(w.out) + "\n", rep


# ----------------------------------------------------------------------
def _fraction_done(orig: Program, L: int, line: int) -> float:
    lay = orig.layers[L]
    tot = done = 0.0
    for i in range(lay.start, lay.end):
        mv = orig.moves.get(i)
        if mv and mv.extruding:
            tot += mv.xy_length
            if i < line:
                done += mv.xy_length
    return done / tot if tot else 0.0


def _check_layers(orig: Program, add: Program, L: int, o: MergeOptions, rep: MergeReport) -> None:
    """Layers of the new parts must line up with the original's from the paused height up."""
    oz = [l.z for l in orig.layers[L:]]
    top = orig.max_z()
    bad = []
    for l in add.layers:
        if l.z < orig.layers[L].z - o.layer_tol or l.z > top + o.layer_tol:
            continue
        if not any(abs(l.z - z) <= o.layer_tol for z in oz):
            bad.append(l.z)
    if bad:
        rep.ok = False
        rep.errors.append(
            f"{len(bad)} layer heights of the new parts (first at Z {bad[0]:.3f}) do not line up "
            "with the paused print's layers. Slice the new parts with the same layer height "
            "and first-layer height as the original.")


def _check_placement(add: Program, outline, zone, z_top: float, o: MergeOptions,
                     rep: MergeReport) -> None:
    keep_off = outline.buffer(o.part_gap)
    in_zone = on_part = off_bed = 0
    for mv in add.moves.values():
        if not mv.extruding:
            continue
        for x, y in ((mv.x0, mv.y0), (mv.x1, mv.y1)):
            if not o.bed.contains(x, y):
                off_bed += 1
        seg = LineString([(mv.x0, mv.y0), (mv.x1, mv.y1)])
        if seg.intersects(keep_off):
            on_part += 1
        elif mv.z1 < z_top - o.layer_tol and segment_hits(zone, (mv.x0, mv.y0), (mv.x1, mv.y1)):
            in_zone += 1
    if off_bed:
        rep.ok = False
        rep.errors.append(f"{off_bed} points of the new parts are outside the bed")
    if on_part:
        rep.ok = False
        rep.errors.append(
            f"the new parts overlap the paused part (or come within {o.part_gap} mm of it) "
            f"in {on_part} moves")
    if in_zone:
        rep.ok = False
        rep.errors.append(
            f"{in_zone} moves of the new parts are inside the no-go zone below the paused "
            f"height: the print head would hit the paused part. Move the new parts further "
            f"away (the head reaches about {max(o.head.minus_x, o.head.plus_x):.0f} mm "
            "sideways from the nozzle).")


def _transition(w: _Writer, prog: Program, target_line: int, seg_start: int, tallest: float,
                o: MergeOptions, router: Optional[TravelRouter] = None, prime: float = 0.0,
                rep: Optional[MergeReport] = None) -> None:
    """Move from wherever the printer is to the start of `prog`'s next stretch.

    Retract, rise above everything on the bed, travel, come down, push the
    filament back.  The source's own lead-in moves (between seg_start and
    target_line) are skipped, but the filament they would have pushed is
    added to the un-retract so nothing is lost or doubled.
    """
    st: State = prog.states[target_line]
    skipped_de = 0.0
    for i in range(seg_start, target_line):
        mv = prog.moves.get(i)
        if mv is not None:
            skipped_de += mv.de
        ln = prog.lines[i]
        if ln.cmd in PASS_THROUGH and ln.cmd not in ("M140", "M190"):
            w.raw(ln.raw)
    w.raw("; ---- printmerge: switch parts ----")
    w.move(de=-o.retract, f=o.retract_f)
    if w.z < tallest - 1e-6:
        # Still below the paused part's top: climb well above it first.
        travel_z = tallest + o.safe_clearance
    else:
        travel_z = max(w.z, st.z) + o.z_hop
    w.move(z=travel_z, f=o.z_f)
    w.move(x=st.x, y=st.y, f=o.travel_f)
    w.move(z=st.z, f=o.z_f)
    w.move(de=o.retract + prime + skipped_de, f=o.retract_f)
    if st.f:
        w.f = None  # force the next printing move to restate its feedrate
    # restore this source's fan and nozzle temperature if they differ
    if abs(st.fan - w.fan) > 0.5:
        w.raw(f"M106 S{fmt(st.fan, 0)}" if st.fan > 0 else "M107")
        w.fan = st.fan
    if st.nozzle_temp and w.nozzle and abs(st.nozzle_temp - w.nozzle) > 0.5:
        w.raw(f"M104 S{fmt(st.nozzle_temp, 0)} T0")
        w.nozzle = st.nozzle_temp


def _emit(w: _Writer, prog: Program, a: int, b: int, router: Optional[TravelRouter],
          rep: MergeReport, o: MergeOptions, source: str) -> None:
    """Copy lines a..b-1 of a source, re-writing motion and filtering commands."""
    for i in range(a, b):
        ln = prog.lines[i]
        mv = prog.moves.get(i)
        if mv is not None:
            if router is not None and not mv.extruding and mv.xy_length > 1e-6 \
                    and not router.clear((w.x, w.y), (mv.x1, mv.y1)):
                # bend this travel around the no-go zone
                path = router.route((w.x, w.y), (mv.x1, mv.y1))
                straight = math.dist((w.x, w.y), (mv.x1, mv.y1))
                start = (w.x, w.y)
                if abs(mv.z1 - w.z) > 1e-6:
                    w.move(z=mv.z1, f=mv.f)
                if mv.de:
                    w.move(de=mv.de, f=mv.f)
                for px, py in path:
                    w.move(x=px, y=py, f=max(mv.f, o.travel_f), comment="detour")
                rep.reroutes.append([start] + path)
                rep.extra_travel_mm += sum(math.dist(p, q) for p, q in
                                           zip([start] + path[:-1], path)) - straight
                continue
            w.move(x=mv.x1, y=mv.y1, z=mv.z1, de=mv.de, f=mv.f)
            continue
        if ln.cmd is None:
            if ln.comment and not ln.raw.strip().startswith(";printmerge"):
                if any(k in ln.comment.lower() for k in ("layer", "type", "structure")):
                    w.raw(ln.raw.strip())
            continue
        if ln.cmd in PASS_THROUGH:
            if source == "add" and ln.cmd in ("M140", "M190"):
                rep.dropped_commands[ln.cmd] = rep.dropped_commands.get(ln.cmd, 0) + 1
                continue
            w.raw(ln.raw)
            p = ln.params
            if ln.cmd == "M106":
                w.fan = p.get("S", 255.0)
            elif ln.cmd == "M107":
                w.fan = 0.0
            elif ln.cmd in ("M104", "M109") and "S" in p:
                w.nozzle = p["S"]
            continue
        if ln.cmd in ("G90", "G91", "M82", "M83", "G92"):
            continue  # handled by the interpreter; output is always absolute
        rep.dropped_commands[ln.cmd] = rep.dropped_commands.get(ln.cmd, 0) + 1
