"""Collision geometry: the part already on the bed, the print head, the no-go zone.

Analogy: think of the print head as a box hanging around the nozzle.  While
the nozzle is lower than the top of the part already on the bed, that box
must never be over the part.  So the nozzle's forbidden area ("no-go zone")
is the part's outline grown by the size of the box in each direction.  The
nozzle may print anywhere outside that zone, and any travel move that would
cut through it is bent around it.
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from typing import Iterable, List, Sequence, Tuple

from shapely.geometry import LineString, MultiPoint, Point, Polygon, box
from shapely.ops import unary_union

XY = Tuple[float, float]


@dataclass
class HeadBox:
    """How far the print head reaches from the nozzle tip, in mm.

    The defaults are a cautious GUESS for the Adventurer 3 (metal shroud plus
    the fan duct).  Josh should measure from the nozzle tip to the outermost
    edge of the head in each direction and put the real numbers here.
    "-X" is toward the left of the bed, "+Y" toward the back.
    """
    minus_x: float = 25.0
    plus_x: float = 25.0
    minus_y: float = 25.0
    plus_y: float = 25.0

    def as_polygon(self) -> Polygon:
        return box(-self.minus_x, -self.minus_y, self.plus_x, self.plus_y)


@dataclass
class Bed:
    """Printable area.  FlashPrint's Adventurer 3 G-code is centred on 0,0."""
    xmin: float = -75.0
    xmax: float = 75.0
    ymin: float = -75.0
    ymax: float = 75.0
    zmax: float = 150.0

    def contains(self, x: float, y: float, margin: float = 0.0) -> bool:
        return (self.xmin + margin <= x <= self.xmax - margin and
                self.ymin + margin <= y <= self.ymax - margin)


def footprint(points: Sequence[XY], extrusion_width: float = 0.45) -> Polygon:
    """Convex outline of a set of extrusion points, grown by half a line width."""
    if len(points) < 3:
        raise ValueError("not enough extrusion points to outline a part")
    return MultiPoint(points).convex_hull.buffer(extrusion_width / 2, join_style=2)


def no_go_zone(part: Polygon, head: HeadBox) -> Polygon:
    """Minkowski sum of the (convex) part outline and the head box.

    For a convex shape and an axis-aligned box this is simply the convex hull
    of the shape copied to each corner of the box.
    """
    hb = head.as_polygon()
    corners = list(hb.exterior.coords)[:4]
    xs, ys = part.exterior.coords.xy
    pts = []
    for cx, cy in corners:
        # Nozzle position p is forbidden when (p + head_box) overlaps the part,
        # i.e. p is in part - head_box: shift by the NEGATIVE corner offsets.
        pts.extend((x - cx, y - cy) for x, y in zip(xs, ys))
    return MultiPoint(pts).convex_hull


def segment_hits(zone: Polygon, a: XY, b: XY) -> bool:
    """True if the straight move a->b passes through the zone's interior."""
    if a == b:
        return zone.contains(Point(a))
    seg = LineString([a, b])
    inter = seg.intersection(zone)
    return inter.length > 1e-6 or zone.contains(Point(a)) or zone.contains(Point(b))


class TravelRouter:
    """Bends travel moves around a convex no-go zone.

    It builds a tiny "visibility graph": the corners of the zone (pushed out
    by a safety margin) plus the start and end points, joined wherever the
    straight line between them stays clear.  The shortest path through that
    graph is the detour.
    """

    def __init__(self, zone: Polygon, margin: float = 1.0):
        self.zone = zone
        self.outer = zone.buffer(margin, join_style=2).simplify(0.2)
        # The detour runs along the pushed-out corners; the check against the
        # ORIGINAL zone means running along the margin line counts as clear.
        self.corners: List[XY] = list(self.outer.exterior.coords)[:-1]

    def clear(self, a: XY, b: XY) -> bool:
        return not segment_hits(self.zone, a, b)

    def route(self, a: XY, b: XY) -> List[XY]:
        """Way-points from a to b (excluding a, including b) avoiding the zone."""
        if self.zone.contains(Point(a)) or self.zone.contains(Point(b)):
            raise ValueError(f"travel end point inside no-go zone: {a} -> {b}")
        if self.clear(a, b):
            return [b]
        nodes: List[XY] = [a, b] + self.corners
        dist = {0: 0.0}
        prev = {}
        heap = [(0.0, 0)]
        done = set()
        while heap:
            d, i = heapq.heappop(heap)
            if i in done:
                continue
            done.add(i)
            if i == 1:
                break
            for j in range(len(nodes)):
                if j == i or j in done:
                    continue
                if not self.clear(nodes[i], nodes[j]):
                    continue
                nd = d + math.dist(nodes[i], nodes[j])
                if nd < dist.get(j, math.inf):
                    dist[j] = nd
                    prev[j] = i
                    heapq.heappush(heap, (nd, j))
        if 1 not in prev:
            raise ValueError(f"no clear travel path from {a} to {b}")
        path = [1]
        while path[-1] != 0:
            path.append(prev[path[-1]])
        return [nodes[k] for k in reversed(path[:-1])]
