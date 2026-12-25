"""Tests for the merge tool.  Run from the repo folder:  python3 -m pytest -q"""
import math
import sys
import time
from pathlib import Path

import pytest
from shapely.geometry import Point

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from print_control.gcode import Program, parse  # noqa: E402
from print_control.geometry import HeadBox, TravelRouter, footprint, no_go_zone, segment_hits  # noqa: E402
from print_control.gx import read_gx, write_gx, load_any, GxInfo  # noqa: E402
from print_control.merge import MergeOptions, locate_resume, merge  # noqa: E402
from print_control.protocol import (FlashForgeClient, packetize, parse_m114, parse_m27,  # noqa: E402
                                 parse_status, pause_at_next_layer)
from print_control.simulator import SimulatedPrinter  # noqa: E402
from print_control.slicer_lite import SliceSettings, box_mesh, slice_parts  # noqa: E402

S = SliceSettings(infill_spacing=4.0)


@pytest.fixture(scope="module")
def scene():
    # running print: a 20x20x15 mm block at the back left
    orig = Program.from_text(slice_parts([box_mesh(20, 20, 15, -40, 40)], S))
    # new parts: a 30x15x4 plate at the front right, a 10x10x10 post at the front left
    # and a 10x10x6 post at the back right; travel from the front-left post to the
    # back-right post must go around the block's no-go zone
    add = Program.from_text(slice_parts([box_mesh(30, 15, 4, 40, -50),
                                         box_mesh(10, 10, 10, -60, -20),
                                         box_mesh(10, 10, 6, 10, 60)], S))
    return orig, add


def layer_at(prog, z):
    return next(i for i, l in enumerate(prog.layers) if l.z >= z - 1e-6)


# ---------------------------------------------------------------- parsing
def test_byte_offsets_match_file_bytes_with_crlf():
    text = "G1 X1\r\n; comment\r\nG1 Y2 E0.5\r\n"
    lines = parse(text)
    raw = text.encode()
    for ln in lines[:3]:
        assert raw[ln.offset:].startswith(ln.raw.encode())


def test_layers_found(scene):
    orig, _ = scene
    zs = orig.layer_heights()
    assert zs[0] == pytest.approx(0.3)
    assert all(b > a for a, b in zip(zs, zs[1:]))
    assert zs[-1] == pytest.approx(14.9, abs=0.01)
    # every extruding move lies inside its layer's line range at that layer's Z
    for lay in orig.layers[:5]:
        for i in range(lay.first_extrusion, lay.end):
            mv = orig.moves.get(i)
            if mv and mv.extruding:
                assert mv.z1 == pytest.approx(lay.z)


# ---------------------------------------------------------------- .gx
def test_gx_round_trip():
    g = b"G1 X1 Y2\n"
    data = write_gx(g, GxInfo(print_seconds=123, nozzle_temp=215))
    gx = read_gx(data)
    assert gx.gcode == g and gx.info.print_seconds == 123 and gx.info.nozzle_temp == 215
    assert gx.gcode_start == 58 + len(gx.bitmap)
    text, start, _ = load_any(data)
    assert text == g.decode() and start == gx.gcode_start


def test_gx_bad_offsets_raise():
    data = bytearray(write_gx(b"G1\n"))
    data[20:24] = (999999).to_bytes(4, "little")
    with pytest.raises(ValueError):
        read_gx(bytes(data))


# ---------------------------------------------------------------- geometry
def test_no_go_zone_size():
    part = footprint([(0, 0), (10, 0), (10, 10), (0, 10)], 0.0)
    zone = no_go_zone(part, HeadBox(5, 5, 5, 5))
    assert zone.contains(Point(-4, 5)) and zone.contains(Point(14, 14))
    assert not zone.contains(Point(-6, 5))


def test_no_go_zone_asymmetric_head():
    part = footprint([(0, 0), (10, 0), (10, 10), (0, 10)], 0.0)
    # head reaches 20 mm to the RIGHT of the nozzle: nozzle must stay 20 mm LEFT of the part
    zone = no_go_zone(part, HeadBox(minus_x=2, plus_x=20, minus_y=2, plus_y=2))
    assert zone.contains(Point(-19, 5)) and not zone.contains(Point(-21, 5))
    assert zone.contains(Point(11.5, 5)) and not zone.contains(Point(12.5, 5))


def test_router_goes_around():
    part = footprint([(0, 0), (10, 0), (10, 10), (0, 10)], 0.0)
    zone = no_go_zone(part, HeadBox(5, 5, 5, 5))
    r = TravelRouter(zone)
    path = r.route((-20, 5), (30, 5))
    pts = [(-20, 5)] + path
    assert len(path) > 1
    for a, b in zip(pts, pts[1:]):
        assert not segment_hits(zone, a, b)


# ---------------------------------------------------------------- merge
def _simulate(text):
    """Replay merged G-code; return list of moves (Program.moves) and marker line."""
    prog = Program.from_text(text)
    marker = next(i for i, l in enumerate(prog.lines) if "all parts together" in l.raw)
    first_motion = next(i for i, l in enumerate(prog.lines) if "switch parts" in l.raw)
    return prog, marker, first_motion


def test_merge_is_safe_and_complete(scene):
    orig, add = scene
    L = layer_at(orig, 8.0)
    out, rep = merge(orig, add, orig.layers[L].start)
    assert rep.ok, rep.errors
    prog, marker, first = _simulate(out)
    zone, z_top = rep.zone, rep.resume_z

    # 1. while the nozzle is below the paused part's top, it never enters the zone
    checked = 0
    for i in range(first, marker + 1):
        mv = prog.moves.get(i)
        if mv is None or max(mv.z0, mv.z1) >= z_top - 1e-6:
            continue
        checked += 1
        assert not segment_hits(zone, (mv.x0, mv.y0), (mv.x1, mv.y1)), prog.lines[i].raw
    assert checked > 100

    # 2. the travel between the two new parts had to be bent around the zone
    assert rep.reroutes

    # 3. after the pause height, extrusion goes up layer by layer (never back down)
    zs = [mv.z1 for i, mv in sorted(prog.moves.items()) if i > marker and mv.extruding]
    assert all(b >= a - 1e-6 for a, b in zip(zs, zs[1:]))
    assert zs[0] == pytest.approx(z_top)

    # 4. filament: merged extrusion = rest of original + all of the new parts (+ prime)
    def pushed(p, a=0, b=None):
        return sum(m.de for i, m in p.moves.items() if m.extruding and a <= i < (b or 10**9))
    expect = pushed(orig, orig.layers[L].first_extrusion) + pushed(add)
    assert pushed(prog) == pytest.approx(expect, rel=0.002)

    # 5. absolute E never jumps backwards by more than one retraction
    last = 0.0
    for i in sorted(prog.moves):
        e = prog.states[i + 1].e if i + 1 < len(prog.states) else prog.final_state.e
        assert e >= last - 1.0 - 1e-6
        last = max(last, e)

    # 6. every original layer from the pause up appears exactly once in the merged file
    orig_layer_count = len(orig.layers) - L
    assert rep.interleaved_layers == orig_layer_count


def test_refuses_too_tall(scene):
    orig, add = scene
    L = layer_at(orig, 12.0)
    _, rep = merge(orig, add, orig.layers[L].start, MergeOptions(max_existing_height=10))
    assert not rep.ok and "only allowed up to 10.0" in rep.errors[0]


def test_refuses_part_too_close(scene):
    orig, _ = scene
    close = Program.from_text(slice_parts([box_mesh(8, 8, 5, -15, 40)], S))  # 13 mm away
    _, rep = merge(orig, close, orig.layers[layer_at(orig, 8)].start)
    assert not rep.ok and any("no-go zone" in e for e in rep.errors)


def test_refuses_overlap(scene):
    orig, _ = scene
    on_top = Program.from_text(slice_parts([box_mesh(8, 8, 5, -40, 40)], S))
    _, rep = merge(orig, on_top, orig.layers[layer_at(orig, 8)].start)
    assert not rep.ok and any("overlap" in e for e in rep.errors)


def test_refuses_mismatched_layers(scene):
    orig, _ = scene
    other = Program.from_text(slice_parts([box_mesh(10, 10, 12, 40, -40)],
                                          SliceSettings(layer_height=0.15)))
    _, rep = merge(orig, other, orig.layers[layer_at(orig, 4)].start)
    assert not rep.ok and any("line up" in e for e in rep.errors)


def test_mid_layer_pause_warns(scene):
    orig, add = scene
    lay = orig.layers[layer_at(orig, 8)]
    mid = (lay.first_extrusion + lay.end) // 2
    _, rep = merge(orig, add, mid)
    assert rep.ok and any("already printed" in w for w in rep.warnings)
    _, rep2 = merge(orig, add, mid, MergeOptions(resume_mode="exact"))
    assert rep2.ok and rep2.resume_line == mid


def test_locate_resume_header_modes(scene):
    orig, _ = scene
    payload = len(orig.text.encode())
    target = orig.lines[orig.layers[10].start].offset
    hdr = 14512
    line, note = locate_resume(orig, target + hdr, payload + hdr, hdr, payload + hdr)
    assert line == orig.layers[10].start and "header" in note
    line, note = locate_resume(orig, target, payload, hdr, payload + hdr)
    assert line == orig.layers[10].start and "starts at the G-code" in note


# ---------------------------------------------------------------- protocol
def test_reply_parsers():
    p = parse_m27("CMD M27 Received.\r\nSD printing byte 1234/5678\r\nLayer: 3/90\r\nok")
    assert (p.byte, p.total, p.layer, p.layers) == (1234, 5678, 3, 90)
    pos = parse_m114("CMD M114 Received.\nX:-12.5 Y:3.25 Z:7.900 A:0 B:0\nok")
    assert (pos.x, pos.y, pos.z) == (-12.5, 3.25, 7.9)
    assert parse_status("MachineStatus: PAUSED\nMoveMode: PAUSED") == "PAUSED"


def test_packets():
    data = bytes(range(256)) * 40  # 10240 bytes -> 3 packets
    pk = list(packetize(data))
    assert len(pk) == 3 and all(len(p) == 4112 for p in pk)
    assert int.from_bytes(pk[2][8:12], "big") == 10240 - 8192


def test_read_only_client_cannot_control():
    sim = SimulatedPrinter()
    try:
        with FlashForgeClient(*sim.address) as c:
            with pytest.raises(PermissionError):
                c.pause()
            assert "M25" not in sim.log
    finally:
        sim.close()


@pytest.mark.parametrize("framing", ["packets", "raw"])
def test_simulated_session(scene, framing):
    """Pause at a layer change, stop, merge, upload, start: all against the simulator."""
    orig, add = scene
    data = write_gx(orig.text.encode())
    text, gstart, gx = load_any(data)
    offs = [orig.lines[l.start].offset for l in orig.layers]
    sim = SimulatedPrinter(bytes_per_sec=60_000, readahead=1024)
    try:
        sim.load_and_start("job.gx", data)
        sim.byte = gstart + orig.lines[orig.layers[layer_at(orig, 6)].start].offset
        with FlashForgeClient(*sim.address, allow_control=True) as c:
            _, after = pause_at_next_layer(c, offs, gstart, readahead=1024, poll=0.01)
            assert c.status() == "PAUSED"
            really = sim.executed_line()
            line, _ = locate_resume(orig, after.byte, after.total, gstart, len(data), 1024)
            c.stop()
            out, rep = merge(orig, add, line, MergeOptions(z_now=c.position().z))
            assert rep.ok
            assert orig.layer_of_line(really) == rep.resume_layer
            merged = write_gx(out.encode())
            c.upload("m.gx", merged, framing=framing)
            assert sim.files["m.gx"] == merged
            c.start("m.gx")
            assert c.status() == "BUILDING_FROM_SD"
    finally:
        sim.close()
