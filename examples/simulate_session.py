"""End-to-end run against the simulated printer (no real printer involved).

1. The simulated Adventurer 3 starts printing the demo vase.
2. "Josh decides to add parts" at about 11 mm.
3. The tool pauses at the next layer change, reads where it stopped, stops
   the job, builds the merged file, uploads it and starts it.
4. Checks: the resume layer is the one the printer really stopped in, the
   uploaded file arrived intact, and the printer is printing it.
Run:  python3 examples/make_demo_gcode.py && python3 examples/simulate_session.py
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from print_control.gcode import Program  # noqa: E402
from print_control.gx import load_any, write_gx  # noqa: E402
from print_control.merge import MergeOptions, locate_resume, merge  # noqa: E402
from print_control.protocol import FlashForgeClient, pause_at_next_layer  # noqa: E402
from print_control.simulator import SimulatedPrinter  # noqa: E402

OUT = ROOT / "examples" / "out"
READAHEAD = 4096  # pretend the firmware's byte counter runs 4 KB ahead


def run(verbose=True):
    say = print if verbose else (lambda *a: None)
    running = (OUT / "vase_running.gx").read_bytes()
    new_parts = (OUT / "new_parts.gcode").read_text()
    text, gstart, gx = load_any(running)
    orig = Program.from_text(text)
    layer_offsets = [orig.lines[l.start].offset for l in orig.layers]

    # 100 KB/s is ~80x faster than a real Adventurer 3 reads G-code
    sim = SimulatedPrinter(bytes_per_sec=100_000, readahead=READAHEAD)
    sim.load_and_start("vase_running.gx", running)
    z10 = next(l for l in orig.layers if l.z >= 10.5)
    sim.byte = gstart + orig.lines[z10.start].offset  # skip ahead to save time
    host, port = sim.address
    log = []
    with FlashForgeClient(host, port, allow_control=True, log=log.append) as c:
        # wait until the print is past ~11 mm, as if Josh walked up then
        z11 = next(l for l in orig.layers if l.z >= 11.0)
        while c.progress().byte - gstart < orig.lines[z11.start].offset:
            time.sleep(0.05)
        say("status before:", c.status(), c.progress())
        before, after = pause_at_next_layer(c, layer_offsets, gstart, readahead=READAHEAD, poll=0.02)
        say("paused:", c.status(), "M27 after pause:", after)
        true_line = sim.executed_line()
        line, note = locate_resume(orig, after.byte, after.total, gstart, len(running),
                                   backup_bytes=READAHEAD)
        say(f"byte count maps to line {line} ({note}); simulator really stopped at line {true_line}")
        c.stop()
        z_now = c.position().z
        out, rep = merge(orig, Program.from_text(new_parts), line,
                         MergeOptions(z_now=z_now))
        say(rep.summary())
        assert rep.ok, rep.errors
        assert orig.layer_of_line(true_line) == rep.resume_layer, "resumed in the wrong layer"
        data = write_gx(out.encode(), gx.info, gx.bitmap)
        (OUT / "merged_vase_plus_parts.gx").write_bytes(data)
        c.upload("merged.gx", data, framing="packets")
        assert sim.files["merged.gx"] == data, "upload corrupted"
        c.start("merged.gx")
        time.sleep(0.2)
        st = c.status()
        say("after start:", st)
        assert st == "BUILDING_FROM_SD"
    sim.close()
    say(f"wrote {OUT / 'merged_vase_plus_parts.gx'}")
    return rep, orig, out, log


if __name__ == "__main__":
    rep, orig, out, log = run()
    print("\ncommands sent to the simulated printer:")
    seen = []
    for l in log:
        if l.startswith(">>") and (not seen or seen[-1] != l):
            seen.append(l)
    print(" ".join(s[3:] for s in seen[:60]))
