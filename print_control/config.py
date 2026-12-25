"""Settings, read from ~/.3dprint-control/config.toml (every key optional)."""
from __future__ import annotations

import os
try:
    import tomllib
except ImportError:  # Python 3.9 / 3.10
    import tomli as tomllib
from dataclasses import dataclass, fields

HOME = os.path.expanduser("~/.3dprint-control")
DEFAULT_PRINTS = os.path.expanduser("~/Library/Mobile Documents/com~apple~CloudDocs/3D Prints Share")


@dataclass
class Config:
    prints_folder: str = DEFAULT_PRINTS   # same folder 3dprint-watcher watches
    merged_subfolder: str = "Merged"      # merged jobs are saved here, inside prints_folder
    printer_host: str = ""                # the Adventurer 3's IP address on your network
    printer_port: int = 8899
    bed_x: float = 150.0                  # Flashforge Adventurer 3 build volume, mm
    bed_y: float = 150.0
    bed_z: float = 150.0
    head_left: float = 25.0               # how far the print head reaches from the nozzle tip, mm
    head_right: float = 25.0              # (a guess until measured)
    head_front: float = 25.0
    head_back: float = 25.0
    max_existing_height: float = 40.0     # no adding parts once the paused part is taller than this
    part_gap: float = 2.0                 # minimum gap between new parts and the paused part
    readahead_bytes: int = 0              # how far the printer's byte counter runs ahead (measure it)

    @property
    def merged_dir(self) -> str:
        return os.path.join(self.prints_folder, self.merged_subfolder)


def load_config(path: str | None = None) -> Config:
    path = path or os.path.join(HOME, "config.toml")
    cfg = Config()
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = tomllib.load(f)
        names = {f.name for f in fields(Config)}
        for k, v in data.items():
            if k in names:
                setattr(cfg, k, v)
    cfg.prints_folder = os.path.expanduser(cfg.prints_folder)
    return cfg
