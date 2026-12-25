"""Draws docs/0_workflow.png: where 3dprint-control sits in the 3D print workflow."""
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

OUT = Path(__file__).resolve().parents[1] / "docs" / "0_workflow.png"
fig, ax = plt.subplots(figsize=(12, 4.6), dpi=110)
ax.set_xlim(0, 12)
ax.set_ylim(0, 4.6)
ax.axis("off")

boxes = [
    (0.2, "Model files\n(STL / 3MF / OBJ)\nin 3D Prints Share", "#eeeeee", ""),
    (2.6, "3dprint-watcher\nchamfer, fit to bed,\nprint-ready STL", "#dbe8fb", "exists"),
    (5.0, "3mf-to-gx\nslice to the\nFlashForge .gx file", "#dbe8fb", "in progress"),
    (7.4, "3dprint-control\nsend, watch, add parts\nto a running print", "#d8f0df", "this repo"),
    (9.8, "Adventurer 3\nover the network\n(port 8899)", "#fde7cf", ""),
]
for x, text, color, tag in boxes:
    ax.add_patch(FancyBboxPatch((x, 1.6), 2.0, 1.5, boxstyle="round,pad=0.08", fc=color, ec="#555"))
    ax.text(x + 1.0, 2.35, text, ha="center", va="center", fontsize=10)
    if tag:
        ax.text(x + 1.0, 3.3, tag, ha="center", fontsize=9, color="#555", style="italic")
for x in (2.2, 4.6, 7.0, 9.4):
    ax.add_patch(FancyArrowPatch((x + 0.05, 2.35), (x + 0.35, 2.35), arrowstyle="-|>",
                                 mutation_scale=18, color="#333"))
ax.add_patch(FancyArrowPatch((10.8, 1.55), (8.4, 1.55), arrowstyle="-|>", mutation_scale=18,
                             color="#b06000", connectionstyle="arc3,rad=-0.35"))
ax.text(9.6, 0.55, "status: progress (bytes, layer), head position", ha="center",
        fontsize=9, color="#b06000")
ax.text(6, 4.25, "Your 3D print workflow", ha="center", fontsize=14, weight="bold")
fig.tight_layout()
fig.savefig(OUT)
print(OUT)
