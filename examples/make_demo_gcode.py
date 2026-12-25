"""Slice the demo scenario with the tiny test slicer (no printer, no slicer app needed).

Scenario: a 40 mm tall round vase is printing at the back left of the bed.
At 12 mm you decide to add a flat tray and two posts in the free space.
Writes into OUT (default examples/out):
  vase_running.gx           the job that is "printing"
  new_parts.gcode           the parts to add, sliced with the same layer height
  new_parts_too_close.gcode a part placed too close, to show the refusal
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import trimesh  # noqa: E402

from print_control.gx import GxInfo, write_gx  # noqa: E402
from print_control.slicer_lite import Placed, box_mesh, slice_parts  # noqa: E402


def cylinder(r, h, x, y, name):
    m = trimesh.creation.cylinder(radius=r, height=h, sections=64)
    m.apply_translation([x, y, h / 2])
    return Placed(m, name)


def make(out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    vase = cylinder(20, 40, -40, 35, "vase")
    running = slice_parts([vase], header="; demo vase (the print already running)")
    (out / "vase_running.gx").write_bytes(write_gx(running.encode(), GxInfo(layer_height_um=200)))
    new = [box_mesh(70, 35, 6, 30, -50, "tray"),
           box_mesh(8, 30, 25, -45, -45, "post 1"),
           box_mesh(8, 30, 25, 60, 40, "post 2")]
    (out / "new_parts.gcode").write_text(slice_parts(new, header="; new parts to add"))
    bad = [box_mesh(8, 30, 20, -10, 35, "too close")]
    (out / "new_parts_too_close.gcode").write_text(slice_parts(bad, header="; too close"))
    return out


if __name__ == "__main__":
    out = make(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "examples" / "out")
    print("wrote", *sorted(p.name for p in out.iterdir()))
