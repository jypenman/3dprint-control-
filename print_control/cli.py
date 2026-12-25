"""Command line for 3dprint-control.

    3dprint-control demo                                   (no printer: builds a demo merge + pictures)
    3dprint-control merge RUNNING.gx NEW_PARTS.gx --z 12   (no printer: builds the merged job)
    3dprint-control merge RUNNING.gx NEW_PARTS.gx --bytes 123456/789000
    3dprint-control status                                 (read-only: asks the printer how it's doing)

Only `status` talks to a printer, and it only asks questions (M27/M114/M119).
There is deliberately no command yet that pauses, stops, uploads or starts a
job on a real printer: that comes after a supervised first test.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

from .config import load_config
from .gcode import Program
from .geometry import Bed, HeadBox
from .gx import GxInfo, load_any, write_gx
from .merge import MergeOptions, locate_resume, merge


def _options(cfg, args) -> MergeOptions:
    head = HeadBox(*args.head) if getattr(args, "head", None) else \
        HeadBox(cfg.head_left, cfg.head_right, cfg.head_front, cfg.head_back)
    bed = Bed(-cfg.bed_x / 2, cfg.bed_x / 2, -cfg.bed_y / 2, cfg.bed_y / 2, cfg.bed_z)
    return MergeOptions(head=head, bed=bed,
                        max_existing_height=getattr(args, "max_height", None) or cfg.max_existing_height,
                        part_gap=cfg.part_gap,
                        resume_mode=getattr(args, "mode", "layer_start"),
                        z_now=getattr(args, "z_now", None))


def _pictures(orig, add, out_text, rep, opts, folder: Path) -> None:
    from . import preview
    folder.mkdir(parents=True, exist_ok=True)
    preview.top_view(orig, add, rep, str(folder / "top_view.png"), opts.head, opts.bed)
    if rep.ok:
        merged = Program.from_text(out_text)
        preview.side_view(orig, merged, rep, str(folder / "side_view.png"), opts.bed)
        preview.view_3d(orig, merged, rep, str(folder / "view_3d.png"), opts.bed)
    print(f"pictures in {folder.resolve()}")


def _merge(args) -> int:
    cfg = load_config(args.config)
    run_path = Path(args.running).expanduser()
    run_bytes = run_path.read_bytes()
    text, gstart, gx = load_any(run_bytes)
    orig = Program.from_text(text)
    add = Program.from_text(load_any(Path(args.new).expanduser().read_bytes())[0])
    if args.line is not None:
        line = args.line
    elif args.bytes:
        done, total = (int(v) for v in args.bytes.split("/"))
        backup = args.backup if args.backup is not None else cfg.readahead_bytes
        line, note = locate_resume(orig, done, total, gstart, len(run_bytes), backup)
        print(f"byte count -> line {line} ({note})")
    elif args.z is not None:
        line = next(l.start for l in orig.layers if l.z >= args.z - 1e-3)
    else:
        print("give --line, --bytes or --z", file=sys.stderr)
        return 2
    opts = _options(cfg, args)
    out, rep = merge(orig, add, line, opts)
    print(rep.summary())
    if args.preview:
        _pictures(orig, add, out, rep, opts, Path(args.preview).expanduser())
    if not rep.ok:
        return 1
    output = Path(args.output).expanduser() if args.output else \
        Path(cfg.merged_dir) / f"{run_path.stem}+added_{time.strftime('%Y-%m-%d_%H%M')}.gx"
    output.parent.mkdir(parents=True, exist_ok=True)
    data = out.encode()
    if output.suffix.lower() == ".gx":
        data = write_gx(data, gx.info if gx else GxInfo(), gx.bitmap if gx else None)
    output.write_bytes(data)
    print(f"wrote {output.resolve()}")
    return 0


def _demo(args) -> int:
    """Build the demo scenario and its pictures; touches no printer."""
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "examples"))
    import make_demo_gcode  # type: ignore
    out = Path(args.out).expanduser() if args.out else Path(tempfile.mkdtemp(prefix="3dprint-control-demo-"))
    make_demo_gcode.make(out)
    print(f"demo files in {out}")
    code = 0
    for new, name in (("new_parts.gcode", "merged_demo.gx"), ("new_parts_too_close.gcode", None)):
        print(f"\n--- adding {new} at 12 mm ---")
        ns = argparse.Namespace(config=args.config, running=str(out / "vase_running.gx"),
                                new=str(out / new), line=None, bytes=None, backup=None, z=12.0,
                                mode="layer_start", head=None, max_height=None, z_now=None,
                                preview=str(out / ("pictures" if name else "pictures_refused")),
                                output=str(out / (name or "unused.gx")))
        r = _merge(ns)
        if name and r != 0:
            code = r
    return code


def _status(args) -> int:
    from .protocol import FlashForgeClient
    cfg = load_config(args.config)
    host = args.host or cfg.printer_host
    if not host:
        print("No printer address: put printer_host in ~/.3dprint-control/config.toml or pass --host")
        return 2
    with FlashForgeClient(host, cfg.printer_port, allow_control=False) as c:
        print("status:", c.status())
        p = c.progress()
        print(f"progress: byte {p.byte}/{p.total} layer {p.layer}/{p.layers}")
        pos = c.position()
        print(f"position: X{pos.x} Y{pos.y} Z{pos.z}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="3dprint-control")
    ap.add_argument("--config", help="settings file (default ~/.3dprint-control/config.toml)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("merge", help="build the merged job (no printer needed)")
    m.add_argument("running", help="the .gx or G-code file that is printing")
    m.add_argument("new", help="the new parts (.gx or G-code), same layer height, placed away from the part")
    m.add_argument("-o", "--output", help="default: <prints folder>/Merged/<name>+added_<time>.gx")
    g = m.add_mutually_exclusive_group()
    g.add_argument("--line", type=int, help="line of the running file where it was paused")
    g.add_argument("--bytes", help="M27 byte count at the pause, e.g. 123456/789000")
    g.add_argument("--z", type=float, help="resume at the first layer at or above this Z")
    m.add_argument("--backup", type=int, help="bytes to step back for read-ahead (default from config)")
    m.add_argument("--mode", choices=["layer_start", "exact"], default="layer_start")
    m.add_argument("--head", type=float, nargs=4, metavar=("LEFT", "RIGHT", "FRONT", "BACK"),
                   help="how far the head reaches from the nozzle, mm (default from config)")
    m.add_argument("--max-height", type=float)
    m.add_argument("--z-now", type=float, help="Z the printer reports after stopping")
    m.add_argument("--preview", help="folder for preview pictures")
    m.set_defaults(func=_merge)

    d = sub.add_parser("demo", help="build a demo merge and pictures (no printer)")
    d.add_argument("--out", help="folder for the demo files (default: a temporary folder)")
    d.set_defaults(func=_demo)

    s = sub.add_parser("status", help="read-only status of the printer")
    s.add_argument("--host", help="printer IP (default printer_host from config)")
    s.set_defaults(func=_status)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
