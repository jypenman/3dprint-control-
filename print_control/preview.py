"""Pictures of a merge: top view with the no-go zone, side view, 3D view."""
from __future__ import annotations

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.collections import LineCollection  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import Polygon as MplPolygon, Rectangle  # noqa: E402
from mpl_toolkits.mplot3d.art3d import Line3DCollection  # noqa: E402

from .gcode import Program  # noqa: E402
from .geometry import Bed, HeadBox  # noqa: E402

GREY, BLUE, GREEN, RED, ORANGE = "#8a8a8a", "#2f6fdb", "#1f9d55", "#d64545", "#f08c00"


def _segments(prog: Program, lo=0, hi=None, zmax=None, zmin=None, every=1):
    segs, zs = [], []
    hi = len(prog.lines) if hi is None else hi
    n = 0
    for i in range(lo, hi):
        mv = prog.moves.get(i)
        if mv is None or not mv.extruding:
            continue
        if zmax is not None and mv.z1 > zmax + 1e-6:
            continue
        if zmin is not None and mv.z1 < zmin - 1e-6:
            continue
        n += 1
        if n % every:
            continue
        segs.append(((mv.x0, mv.y0, mv.z0), (mv.x1, mv.y1, mv.z1)))
    return segs


def _split_merged(merged: Program):
    marker = next(i for i, l in enumerate(merged.lines) if "all parts together" in l.raw)
    return marker


def top_view(orig: Program, add: Program, rep, path: str, head: HeadBox = HeadBox(),
             bed: Bed = Bed()):
    fig, ax = plt.subplots(figsize=(8, 8), dpi=110)
    ax.add_patch(Rectangle((bed.xmin, bed.ymin), bed.xmax - bed.xmin, bed.ymax - bed.ymin,
                           fill=False, lw=2, ec="black"))
    zone = rep.zone
    ax.add_patch(MplPolygon(list(zone.exterior.coords), closed=True, fc=RED, alpha=0.15,
                            ec=RED, lw=1.5, hatch="//", label="no-go zone for the nozzle "
                            "(while below the paused height)"))
    # paused part: its top layer
    top = [s for s in _segments(orig, zmax=rep.resume_z, zmin=rep.resume_z - 0.25)]
    ax.add_collection(LineCollection([(a[:2], b[:2]) for a, b in top], colors=GREY, lw=0.8,
                                     label=f"paused part (top at Z {rep.resume_z:.1f} mm)"))
    ax.add_patch(MplPolygon(list(rep.existing_outline.exterior.coords), fill=False, ec="black",
                            lw=1, ls="--"))
    # new parts: first layer
    z0 = add.layers[0].z
    first = _segments(add, zmax=z0)
    ax.add_collection(LineCollection([(a[:2], b[:2]) for a, b in first], colors=BLUE, lw=0.7,
                                     label="new parts (first layer)"))
    for k, route in enumerate(rep.reroutes[:40]):
        xs, ys = zip(*route)
        ax.plot(xs, ys, color=ORANGE, lw=1.2, ls="-", alpha=0.8,
                label="travel bent around the zone" if k == 0 else None)
    # show the head box at the closest new-part point to the zone, for scale
    cx, cy = rep.existing_outline.centroid.coords[0]
    hx, hy = min(((a[0], a[1]) for a, b in first),
                 key=lambda p: (p[0] - cx) ** 2 + (p[1] - cy) ** 2)
    ax.add_patch(Rectangle((hx - head.minus_x, hy - head.minus_y), head.minus_x + head.plus_x,
                           head.minus_y + head.plus_y, fill=False, ec="purple", lw=1.5,
                           label="print head outline (must stay off the dashed part outline)"))
    ax.plot([hx], [hy], "o", color="purple", ms=4)
    ax.set_xlim(bed.xmin - 5, bed.xmax + 5)
    ax.set_ylim(bed.ymin - 5, bed.ymax + 5)
    ax.set_aspect("equal")
    ax.set_xlabel("X (mm)  (bed centre is 0,0)")
    ax.set_ylabel("Y (mm)  (back of the bed is up)")
    ax.set_title("Top view: where the new parts may go" if rep.ok else
                 "REFUSED: the head would hit the paused part")
    ax.legend(loc="upper right", fontsize=8, framealpha=0.9)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def side_view(orig: Program, merged: Program, rep, path: str, bed: Bed = Bed()):
    """X-Z side view coloured by when each part of the print happens."""
    marker = _split_merged(merged)
    fig, ax = plt.subplots(figsize=(10, 5), dpi=110)
    old = _segments(orig, hi=orig.layers[rep.resume_layer].start, every=1)
    pre = _segments(merged, hi=marker, every=1)
    after = _segments(merged, lo=marker, every=1)
    for segs, col, lab in ((old, GREY, "1. already printed before the pause"),
                           (pre, BLUE, "2. new parts, printed up to the paused height"),
                           (after, GREEN, "3. everything together, layer by layer")):
        ax.add_collection(LineCollection([((a[0], a[2]), (b[0], b[2])) for a, b in segs],
                                         colors=col, lw=1.2, label=lab))
    ax.axhline(rep.resume_z, color=RED, ls="--", lw=1)
    ax.text(bed.xmin + 2, rep.resume_z + 0.6, f"paused at Z {rep.resume_z:.1f} mm", color=RED)
    ax.set_xlim(bed.xmin - 5, bed.xmax + 5)
    zmax = max(orig.max_z(), merged.max_z()) + 5
    ax.set_ylim(0, zmax)
    ax.set_xlabel("X (mm)")
    ax.set_ylabel("Z height (mm)")
    ax.set_title("Side view: what prints when")
    ax.legend(handles=[Line2D([], [], color=c, lw=3, label=l) for c, l in (
        (GREY, "1. already printed before the pause"),
        (BLUE, "2. new parts, printed up to the paused height"),
        (GREEN, "3. everything together, layer by layer"))], loc="upper right", fontsize=8)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def view_3d(orig: Program, merged: Program, rep, path: str, bed: Bed = Bed()):
    marker = _split_merged(merged)
    fig = plt.figure(figsize=(9, 7), dpi=110)
    ax = fig.add_subplot(projection="3d")
    old = _segments(orig, hi=orig.layers[rep.resume_layer].start, every=6)
    pre = _segments(merged, hi=marker, every=3)
    after = _segments(merged, lo=marker, every=6)
    for segs, col, lab in ((old, GREY, "already printed"), (pre, BLUE, "new parts, catching up"),
                           (after, GREEN, "all together")):
        ax.add_collection3d(Line3DCollection(segs, colors=col, lw=0.4, label=lab))
    ax.set_xlim(bed.xmin, bed.xmax)
    ax.set_ylim(bed.ymin, bed.ymax)
    ax.set_zlim(0, max(orig.max_z(), merged.max_z()) + 5)
    ax.set_box_aspect((1, 1, 0.45))
    ax.view_init(elev=24, azim=-60)
    ax.set_xlabel("X")
    ax.set_ylabel("Y")
    ax.set_zlabel("Z")
    ax.set_title("3D toolpaths of the merged job")
    ax.legend(handles=[Line2D([], [], color=c, lw=3, label=l) for c, l in (
        (GREY, "already printed before the pause"), (BLUE, "new parts, catching up"),
        (GREEN, "all together"))], loc="upper left", fontsize=8)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
