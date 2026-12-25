# 3dprint-control

A terminal tool for the Mac that talks to the FlashForge **Adventurer 3** over the network, so the
printer doesn't depend on FlashPrint 5 (Intel-only, no longer developed). It's the last step of the
3D print workflow:

![workflow](docs/0_workflow.png)

The first feature is the one FlashPrint can't do at all: **adding parts to a print that's already running.**

> Status, Dec 2026: prototype, tested against a **simulated** printer only. Nothing in this repo has
> been run against the real printer yet. The only command that contacts a printer is `status`, which
> only asks questions.

## Adding parts to a running print

You start a print, then decide to use the empty bed space. The tool:

1. **Pauses at the next layer change.** It has the same file the printer is running, so it knows the
   byte where each layer starts. It watches the printer's byte counter (`M27`) and pauses (`M25`) as
   soon as the counter passes a layer start. So it picks the pause point itself, then confirms it.
2. **Stops the job** (`M26`). The Adventurer 3 has no known "resume from byte N" command, so the
   old job is replaced by a merged one.
3. **Builds the merged job:**
   - the new parts print from the bed up to just below the paused height, with the print head kept
     out of a **no-go zone** around the paused part (its outline grown by the size of the head).
     Travel moves that would cross the zone go around it. New parts placed too close are refused;
   - from the paused layer up, every part prints together, one layer at a time;
   - the original job's end G-code finishes it.
4. **Uploads and starts** the merged file (`M28` / `M29` / `M23`).

Rules: it refuses once the paused part is taller than `max_existing_height` (40 mm), refuses parts
that overlap the paused part or sit in the no-go zone, and refuses if the new parts' layers don't
line up with the original's (slice them with the same layer height and first-layer height).

| Where the new parts may go | What prints when |
|---|---|
| ![top](docs/1_top_view.png) | ![side](docs/2_side_view.png) |
| ![3d](docs/3_view_3d.png) | ![refused](docs/4_refused_too_close.png) |

## Install (on the Mac)
```
cd ~/Documents/GitHub/3dprint-control-
./install.sh                      # own Python environment in ~/.3dprint-control, runs the tests
3dprint-control demo              # demo merge + pictures, no printer
```
Then put the printer's IP address in `~/.3dprint-control/config.toml` (`printer_host`), and:
```
3dprint-control status                                   # read-only
3dprint-control merge RUNNING.gx NEW_PARTS.gx --z 12      # merged job -> 3D Prints Share/Merged/
3dprint-control merge RUNNING.gx NEW_PARTS.gx --bytes 3028888/8345108 --preview ~/Desktop/pics
```
Libraries (from PyPI, into `~/.3dprint-control/venv`): numpy, shapely, trimesh, matplotlib, pytest
(tomli on Python older than 3.11).

## Not known yet about the Adventurer 3

Based on community write-ups of the network protocol (Parallel-7 flashforge-api-docs, take4-blue,
Slugger2k/FlashForgePrinterApi, modrzew/hass-flashforge-adventurer-3), none of it FlashForge's own
documentation.

| Question | Why it matters | How the code copes for now |
|---|---|---|
| What does homing Z (`G28`) do to the bed? | If the bed rises to a switch at the nozzle, the paused part hits the head. | The merged file never homes Z. It sets Z with `G92` from the printer's reading after the stop and homes only X and Y, at a safe height. |
| What does Stop (`M26`) do? (bed move, heaters off, a dialog on the screen) | Z position, and the part loosening as the bed cools. | Reads `M114` after the stop; the preamble reheats. |
| Does `M27` count from the start of the `.gx` file or of the G-code? Does it read ahead? | The exact resume point. | Works out which by comparing totals; `readahead_bytes` setting; the pause waits past the layer start. |
| Are `G92`, `M6`/`M7` (heat waits) accepted? | The preamble. | The preamble is one editable template in `merge.py`. |
| Upload: 4112-byte packets with a CRC, or raw bytes? | Sending files. | Both are written; the simulator accepts both. |
| `.gx` header layout | Writing files the printer accepts. | Checked on read; plain G-code also works. Shared with the 3mf-to-gx translator later. |
| Size of the head around the nozzle | Size of the no-go zone. | 25 mm each way is a guess: measure and set `head_left/right/front/back`. |

## First real test (only with someone watching the printer)
1. Read-only: `3dprint-control status` while a normal print runs, to record what `M27`, `M114`,
   `M119` really return.
2. Empty bed: watch what the platform does on homing and on Stop.
3. Measure the print head from the nozzle tip to each edge.
4. Compare one real FlashPrint `.gx` with the header layout in `gx.py`.
5. Tiny print: a 20 x 20 mm cube, pause at 3 mm, add a 10 x 10 x 6 mm cube 70 mm away. Hand on the
   power switch.

Risks: the head hitting the paused part if homing or the zone is wrong; a weaker seam where the
paused part cooled; the part loosening while the bed is off.

## Roadmap
1. **Read-only checks on the real printer** (above). *Next.*
2. **Send jobs from the Mac:** upload and start `.gx` files and watch progress, replacing FlashPrint's
   send step. Takes the output of the 3mf-to-gx translator.
3. **Add parts to a running print:** this prototype, after the real tests.
4. **Prints FlashPrint can't do:**
   - planned pauses to drop in nuts, magnets or weights, then print over them;
   - colour changes at chosen heights;
   - several jobs back to back with the same bed.
5. **Sense a part on the bed and print onto it:** place an object, find where it is, then print
   additions on top of it or around it. The Adventurer 3 has a built-in camera; whether its picture
   is good enough to locate a part (for example with printed corner markers) is still to be tested.
   The nozzle can't safely be used as a touch probe on this printer.

## Files
- `print_control/gcode.py`: G-code parser, machine-state interpreter, layer finder
- `print_control/gx.py`: FlashForge `.gx` reader / writer
- `print_control/geometry.py`: head box, no-go zone, travel detours
- `print_control/merge.py`: the merge, its rules and report
- `print_control/protocol.py`: network client (read-only unless created with `allow_control=True`), pause at next layer
- `print_control/simulator.py`: pretend Adventurer 3 for the tests
- `print_control/slicer_lite.py`: tiny test slicer for demos only (real parts come from FlashPrint or the translator)
- `print_control/preview.py`, `print_control/cli.py`, `print_control/config.py`
- `tests/test_merge.py` (19 tests), `tests/make_workflow_diagram.py`
- `examples/make_demo_gcode.py`, `examples/simulate_session.py`
