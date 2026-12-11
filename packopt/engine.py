"""
PackOpt engine: pick the right-sized box (or set of boxes) for a shipment.

Units: centimetres, kilograms, and whatever currency your costs are in.

Pipeline
  1. Expand items by quantity, sort largest-first.
  1b. Each piece grows by its protective wrap (paper / bubble) on every side.
      With a bundle wrap, all pieces are first stacked into one compact block,
      the block is wrapped, and the wrapped block is packed as a single parcel.
  2. For every box in the catalog, try a 3D "extreme-point" packing that allows
     all 6 rotations (unless an item is marked this_side_up) and requires
     items to be supported from below (no floating items).
  3. Every box that holds everything (within weight limit) is costed:
       box price + void-fill + shipping on billable (dimensional) weight
     and scored for sustainability (corrugate mass, CO2e, fill ratio).
  4. If no single box fits, items are split across boxes greedily.
  5. A "right-sized" custom box is also suggested from the tightest packing.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from itertools import permutations
from typing import Iterable

# --------------------------------------------------------------------------- #
# Defaults – every one of these can be overridden per request.
# --------------------------------------------------------------------------- #
DEFAULT_SETTINGS = {
    "padding_cm": 1.0,            # clearance on the four sides
    "cushion_cm": 1.0,
    "bundle_wrap": "none",        # wrap ALL items together as one parcel: none|paper|bubble|bubble2            # cushion layer under the bottom and over the top
    "wall_thickness_cm": 0.4,     # single-wall corrugate ≈ 4 mm (inner -> outer)
    "dim_divisor": 5000,          # cm³/kg (most carriers; 6000 for some)
    "ship_base": 5.00,            # flat cost per parcel
    "ship_per_kg": 1.20,          # cost per billable kg
    "void_fill_per_litre": 0.02,  # paper/air-pillow cost per litre of empty space
    "board_gsm": 550,             # corrugated board grammage (g/m²), single wall
    "co2_per_kg_board": 0.80,     # kg CO2e per kg corrugate (EU avg, cradle-to-gate)
    "co2_per_kg_km": 0.00011,     # kg CO2e per billable kg·km (road parcel)
    "distance_km": 500,
    "min_support": 0.6,           # fraction of an item's base that must be supported
    "objective": "cost",          # "cost" | "co2" | "balanced"
}

# Protective wraps. thickness = added on every side of the item;
# area_factor = sheet area / item surface area (overlap, folds, layers).
WRAP_TYPES = {
    "none":    {"label": "No wrap",               "thickness_cm": 0.0, "area_factor": 0.0,
                "kg_per_m2": 0.0,   "cost_per_m2": 0.0,  "co2_per_kg": 0.0},
    "paper":   {"label": "Kraft paper wrap",      "thickness_cm": 0.3, "area_factor": 1.4,
                "kg_per_m2": 0.08,  "cost_per_m2": 0.10, "co2_per_kg": 1.1},
    "bubble":  {"label": "Bubble wrap, 1 layer",  "thickness_cm": 0.6, "area_factor": 1.3,
                "kg_per_m2": 0.045, "cost_per_m2": 0.20, "co2_per_kg": 2.5},
    "bubble2": {"label": "Bubble wrap, 2 layers", "thickness_cm": 1.2, "area_factor": 2.8,
                "kg_per_m2": 0.045, "cost_per_m2": 0.20, "co2_per_kg": 2.5},
}

DEFAULT_BOXES = [
    # name, inner L, W, H (cm), unit cost, max load kg
    ("XS mailer",       15, 10,  5, 0.25,  2),
    ("S mailer",        22, 16,  6, 0.32,  3),
    ("Book box",        32, 23,  8, 0.45,  5),
    ("Small cube",      20, 20, 20, 0.55, 10),
    ("Shoe box",        35, 25, 13, 0.60, 10),
    ("Medium flat",     40, 30, 10, 0.65, 12),
    ("Medium",          40, 30, 20, 0.85, 18),
    ("Medium tall",     30, 30, 40, 0.95, 18),
    ("Large",           50, 40, 30, 1.25, 25),
    ("Large cube",      45, 45, 45, 1.45, 25),
    ("XL",              60, 40, 40, 1.65, 30),
    ("XXL",             80, 60, 50, 2.40, 30),
]


# --------------------------------------------------------------------------- #
# Data classes
# --------------------------------------------------------------------------- #
@dataclass
class Item:
    name: str
    l: float
    w: float
    h: float
    weight: float
    qty: int = 1
    this_side_up: bool = False   # if True, only rotations about vertical axis
    wrap: str = "none"           # key of WRAP_TYPES
    core: tuple = ()             # product dims before wrapping (set by _expand)
    wrap_cm: float = 0.0
    wrap_m2: float = 0.0
    wrap_cost: float = 0.0
    wrap_co2: float = 0.0

    @property
    def volume(self) -> float:
        return self.l * self.w * self.h


@dataclass
class Box:
    name: str
    l: float
    w: float
    h: float
    cost: float
    max_weight: float = 30.0
    custom: bool = False

    @property
    def volume(self) -> float:
        return self.l * self.w * self.h


@dataclass
class Placement:
    item: str
    x: float
    y: float
    z: float
    l: float
    w: float
    h: float
    wrap: str = "none"
    wrap_cm: float = 0.0
    wrap_cost: float = 0.0
    wrap_co2: float = 0.0
    core: tuple = ()


@dataclass
class PackedBox:
    box: Box
    placements: list[Placement] = field(default_factory=list)
    weight: float = 0.0
    metrics: dict = field(default_factory=dict)
    bundle: dict | None = None    # outer wrap around all items, when bundled


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #
EPS = 1e-6


def _orientations(it: Item) -> list[tuple[float, float, float]]:
    if it.this_side_up:
        dims = {(it.l, it.w, it.h), (it.w, it.l, it.h)}
    else:
        dims = set(permutations((it.l, it.w, it.h)))
    return sorted(dims)


def _overlap(r, x, y, z, l, w, h) -> bool:
    ax, ay, az, al, aw, ah = r
    return (x < ax + al - EPS and ax < x + l - EPS and
            y < ay + aw - EPS and ay < y + w - EPS and
            z < az + ah - EPS and az < z + h - EPS)


def _inside(r, x, y, z) -> bool:
    ax, ay, az, al, aw, ah = r
    return (ax - EPS < x < ax + al - EPS and ay - EPS < y < ay + aw - EPS
            and az - EPS < z < az + ah - EPS)


def _support_ratio(raw, x, y, z, l, w) -> float:
    if z < EPS:
        return 1.0
    area = 0.0
    for (px, py, pz, pl, pw, ph) in raw:
        if abs(pz + ph - z) < EPS:
            ox = min(x + l, px + pl) - max(x, px)
            oy = min(y + w, py + pw) - max(y, py)
            if ox > EPS and oy > EPS:
                area += ox * oy
    return area / (l * w)


_ORDERS = [
    lambda i: (i.volume, max(i.l, i.w, i.h)),                  # biggest first
    lambda i: (max(i.l, i.w, i.h), i.volume),                  # longest first
    lambda i: (sorted((i.l, i.w, i.h))[1] * max(i.l, i.w, i.h), i.volume),  # largest face
]


RESTART_MAX_PIECES = 40   # extra shuffled attempts only for orders this small
RESTARTS = 6


def _rand(seed: int):
    """Park–Miller generator: identical sequence in Python and in the web app."""
    while True:
        seed = seed * 16807 % 2147483647
        yield seed / 2147483647


def _orderings(items: list[Item], restarts: bool = True):
    for key in _ORDERS:
        yield sorted(items, key=key, reverse=True)
    if restarts and len(items) <= RESTART_MAX_PIECES:
        for k in range(RESTARTS):
            rnd = _rand(1234 + 7919 * k)
            keys = [i.volume * (0.7 + 0.6 * next(rnd)) for i in items]
            idx = sorted(range(len(items)), key=lambda j: keys[j], reverse=True)
            yield [items[j] for j in idx]


def pack_into(box: Box, items: list[Item], padding: float, min_support: float,
              allow_partial: bool = False):
    """Try several item orderings; keep the result that places the most volume.

    Three fixed orderings first; for small orders, a few seeded random
    orderings follow when none of those fitted everything.
    """
    best = None
    for ordered in _orderings(items, restarts=not allow_partial):
        res = _pack_once(box, ordered, padding, min_support, allow_partial)
        if not res[1]:
            return res
        packed_vol = sum(p.l * p.w * p.h for p in res[0])
        if best is None or packed_vol > best[0]:
            best = (packed_vol, res)
    return best[1]


def _project(raw, pt, axis):
    """Slide a point toward the origin along one axis until it meets an item or wall."""
    a, b, c = (axis + 1) % 3, (axis + 2) % 3, axis
    lim = 0.0
    for r in raw:
        lo, size = r[:3], r[3:]
        if (lo[a] - EPS <= pt[a] < lo[a] + size[a] - EPS and
                lo[b] - EPS <= pt[b] < lo[b] + size[b] - EPS):
            face = lo[c] + size[c]
            if face <= pt[c] + EPS and face > lim:
                lim = face
    q = list(pt)
    q[c] = lim
    return tuple(q)


def _pack_once(box: Box, items: list[Item], padding: float, min_support: float,
               allow_partial: bool = False) -> tuple[list[Placement], list[Item], float]:
    """Extreme-point heuristic. Returns (placements, unplaced_items, weight).

    Each item is tried at every extreme point in every allowed rotation; the
    placement that keeps the overall bounding block smallest wins (ties: lowest,
    then back-most, then left-most). This naturally builds compact, stable stacks.
    """
    ps, pt = padding if isinstance(padding, tuple) else (padding, padding)
    L, W, H = box.l - 2 * ps, box.w - 2 * ps, box.h - 2 * pt
    if min(L, W, H) <= 0:
        return [], list(items), 0.0

    raw: list[tuple] = []           # (x, y, z, l, w, h) in usable space
    out: list[Placement] = []
    points = [(0.0, 0.0, 0.0)]
    unplaced: list[Item] = []
    weight = 0.0
    bx = by = bz = 0.0

    for idx, it in enumerate(items):
        best = None
        if weight + it.weight <= box.max_weight + EPS:
            orients = _orientations(it)
            mn = min(orients[0])
            for (px, py, pz) in points:
                if px + mn > L + EPS or py + mn > W + EPS or pz + mn > H + EPS:
                    continue
                # Nothing placed reaches past (bx, by, bz): no collision possible there.
                clear = px >= bx - EPS or py >= by - EPS or pz >= bz - EPS
                for (l, w, h) in orients:
                    if px + l > L + EPS or py + w > W + EPS or pz + h > H + EPS:
                        continue
                    nb = max(bx, px + l) * max(by, py + w) * max(bz, pz + h)
                    score = (nb, pz + h, pz, py, px)   # tie-break: keep it low and flat
                    if best is not None and not score < best[0]:
                        continue                       # cannot win: skip the costly checks
                    if not clear and any(_overlap(r, px, py, pz, l, w, h) for r in raw):
                        continue
                    if _support_ratio(raw, px, py, pz, l, w) < min_support:
                        continue
                    best = (score, px, py, pz, l, w, h)
        if best is None:
            unplaced.append(it)
            if not allow_partial:
                return out, unplaced + list(items[idx + 1:]), weight
            continue
        _, x, y, z, l, w, h = best
        raw.append((x, y, z, l, w, h))
        out.append(Placement(it.name, round(x + ps, 2), round(y + ps, 2),
                             round(z + pt, 2), l, w, h, it.wrap, it.wrap_cm,
                             it.wrap_cost, it.wrap_co2, it.core))
        weight += it.weight
        bx, by, bz = max(bx, x + l), max(by, y + w), max(bz, z + h)
        points.remove((x, y, z))
        new = (x, y, z, l, w, h)
        points = [pt for pt in points if not _inside(new, *pt)]
        fresh = []
        # Extreme points: the three corners of the new item, plus each corner
        # slid back along the other two axes so gaps behind/below are found.
        for corner, axes in (((x + l, y, z), (1, 2)), ((x, y + w, z), (0, 2)),
                             ((x, y, z + h), (0, 1))):
            fresh.append(corner)
            for ax in axes:
                fresh.append(_project(raw, corner, ax))
        points += [pt for pt in fresh if not any(_inside(r, *pt) for r in raw)]
        points = sorted(set(points), key=lambda p: (p[2], p[1], p[0]))
    return out, unplaced, weight


# --------------------------------------------------------------------------- #
# Cost & sustainability model
# --------------------------------------------------------------------------- #
def evaluate(pb: PackedBox, items_volume: float, s: dict, wrap: tuple | None = None) -> dict:
    """Cost and CO2e of a box. Everything here depends only on the box and the
    items' totals, so it can be computed before packing (pass wrap totals)."""
    b = pb.box
    t = s["wall_thickness_cm"]
    oL, oW, oH = b.l + 2 * t, b.w + 2 * t, b.h + 2 * t
    outer_vol = oL * oW * oH
    dim_weight = outer_vol / s["dim_divisor"]
    billable = max(pb.weight, dim_weight)
    void_l = max(b.volume - items_volume, 0) / 1000.0

    # Regular slotted carton blank ≈ (2L+2W+tab) × (H + W) ; tab ≈ 3.5 cm
    blank_m2 = ((2 * oL + 2 * oW + 3.5) * (oH + oW)) / 10_000
    board_kg = blank_m2 * s["board_gsm"] / 1000
    box_cost = b.cost
    fill_cost = void_l * s["void_fill_per_litre"]
    ship_cost = s["ship_base"] + s["ship_per_kg"] * billable
    co2_board = board_kg * s["co2_per_kg_board"]
    co2_ship = billable * s["distance_km"] * s["co2_per_kg_km"]
    if wrap is None:
        wrap = (sum(p.wrap_cost for p in pb.placements), sum(p.wrap_co2 for p in pb.placements))
    wrap_cost, wrap_co2 = wrap

    return {
        "box": b.name,
        "inner_cm": [b.l, b.w, b.h],
        "outer_cm": [round(oL, 1), round(oW, 1), round(oH, 1)],
        "fill_ratio": round(items_volume / b.volume, 3),
        "void_litres": round(void_l, 2),
        "actual_kg": round(pb.weight, 2),
        "dim_kg": round(dim_weight, 2),
        "billable_kg": round(billable, 2),
        "dim_weight_applies": dim_weight > pb.weight,
        "board_kg": round(board_kg, 3),
        "cost": {
            "box": round(box_cost, 2),
            "void_fill": round(fill_cost, 2),
            "wrap": round(wrap_cost, 2),
            "shipping": round(ship_cost, 2),
            "total": round(box_cost + fill_cost + wrap_cost + ship_cost, 2),
        },
        "co2_kg": {
            "packaging": round(co2_board, 3),
            "wrap": round(wrap_co2, 3),
            "transport": round(co2_ship, 3),
            "total": round(co2_board + wrap_co2 + co2_ship, 3),
        },
        "_raw": (box_cost + fill_cost + wrap_cost + ship_cost, co2_board + wrap_co2 + co2_ship),
    }


def _objective(m: dict, s: dict, ref: tuple | None = None) -> float:
    """Score to minimise. ref = (lowest cost, lowest CO2e) among the candidate
    boxes, so "balanced" weighs both relative to the best achievable."""
    cost, co2 = m["_raw"]
    if s["objective"] == "co2":
        return co2
    if s["objective"] == "balanced" and ref:
        return cost / max(ref[0], EPS) + co2 / max(ref[1], EPS)
    return cost


def _dims_fit(b: Box, items: list[Item], pads: tuple) -> bool:
    """Quick check that every piece fits the box's usable space in some allowed rotation."""
    ps, pt = pads
    L, W, H = b.l - 2 * ps, b.w - 2 * ps, b.h - 2 * pt
    return all(any(l <= L + EPS and w <= W + EPS and h <= H + EPS
                   for (l, w, h) in _orientations(i)) for i in items)


def _clean(m: dict) -> dict:
    return {k: v for k, v in m.items() if not k.startswith("_")}


def _sum_metrics(ms: list[dict]) -> dict:
    tot = lambda k, sub: round(sum(m[k][sub] for m in ms), 3)  # noqa: E731
    return {
        "cost": {k: round(sum(m["cost"][k] for m in ms), 2)
                 for k in ("box", "void_fill", "wrap", "shipping", "total")},
        "co2_kg": {k: tot("co2_kg", k) for k in ("packaging", "wrap", "transport", "total")},
        "board_kg": round(sum(m["board_kg"] for m in ms), 3),
        "void_litres": round(sum(m["void_litres"] for m in ms), 2),
        "billable_kg": round(sum(m["billable_kg"] for m in ms), 2),
    }


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def _coerce_items(raw: Iterable) -> list[Item]:
    out = []
    for r in raw:
        out.append(r if isinstance(r, Item) else Item(
            name=r.get("name", "item"),
            l=float(r["l"]), w=float(r["w"]), h=float(r["h"]),
            weight=float(r.get("weight", 0)),
            qty=int(r.get("qty", 1)),
            this_side_up=bool(r.get("this_side_up", False)),
            wrap=str(r.get("wrap", "none"))))
    return out


def _coerce_boxes(raw) -> list[Box]:
    if raw is None:
        return [Box(n, l, w, h, c, mw) for n, l, w, h, c, mw in DEFAULT_BOXES]
    out = []
    for r in raw:
        out.append(r if isinstance(r, Box) else Box(
            name=r["name"], l=float(r["l"]), w=float(r["w"]), h=float(r["h"]),
            cost=float(r.get("cost", 0)), max_weight=float(r.get("max_weight", 30))))
    return out


def _wrap_types(s: dict) -> dict:
    wt = {k: dict(v) for k, v in WRAP_TYPES.items()}
    for k, v in (s.get("wraps") or {}).items():
        wt.setdefault(k, dict(WRAP_TYPES["none"], label=k)).update(v)
    return wt


def _expand(items: list[Item], s: dict) -> list[Item]:
    """One entry per physical piece, grown by its protective wrap."""
    wraps = _wrap_types(s)
    flat, seen = [], {}
    for it in items:
        wp = wraps.get(it.wrap)
        if wp is None:
            raise ValueError(f"Unknown wrap '{it.wrap}'. Use one of {sorted(wraps)}")
        t = wp["thickness_cm"]
        area_m2 = 2 * (it.l * it.w + it.l * it.h + it.w * it.h) / 10_000 * wp["area_factor"]
        wkg = area_m2 * wp["kg_per_m2"]
        for i in range(it.qty):
            nm = f"{it.name}" + (f" #{i+1}" if it.qty > 1 else "")
            seen[nm] = seen.get(nm, 0) + 1
            if seen[nm] > 1:
                nm = f"{nm} ({seen[nm]})"
            flat.append(Item(nm, it.l + 2 * t, it.w + 2 * t, it.h + 2 * t,
                             it.weight + wkg, 1, it.this_side_up, it.wrap,
                             (it.l, it.w, it.h), t, area_m2,
                             area_m2 * wp["cost_per_m2"], wkg * wp["co2_per_kg"]))
    flat.sort(key=lambda i: (i.volume, max(i.l, i.w, i.h), i.weight), reverse=True)
    return flat


def _pads(s: dict) -> tuple:
    return (s["padding_cm"], s["cushion_cm"])


_POS_X = ("left", "centre", "right")
_POS_Y = ("back", "middle", "front")


def _pose(p: Placement) -> str:
    if not p.core:
        return ""
    l, w, h = p.core
    ph = p.h - 2 * p.wrap_cm
    if abs(ph - min(l, w, h)) < 1e-6:
        return "lying flat"
    if abs(ph - h) < 1e-6:
        return "upright"
    return "on its side"


def _where(cx: float, cy: float) -> str:
    return f"{_POS_Y[min(int(cy * 3), 2)]}-{_POS_X[min(int(cx * 3), 2)]}"


def _layer_lines(pls, ox, oy, oz, L, W) -> list[str]:
    """Describe placements layer by layer, positions relative to an L×W area at (ox, oy)."""
    out = []
    layers = sorted({round(p.z, 1) for p in pls})
    for li, z in enumerate(layers, 1):
        names = []
        for p in sorted((p for p in pls if round(p.z, 1) == z), key=lambda p: (p.y, p.x)):
            cx, cy = (p.x - ox + p.l / 2) / L, (p.y - oy + p.w / 2) / W
            names.append(f"{p.item} {_pose(p)} at {_where(cx, cy)}".replace("  ", " "))
        label = "bottom layer" if li == 1 else f"layer {li} ({z - oz:g} cm up)"
        out.append(f"{label}: " + "; ".join(names))
    return out


def packing_instructions(pb: PackedBox, s: dict) -> list[str]:
    """Plain steps a packer can follow, bottom layer first."""
    wraps = _wrap_types(s)
    b, steps = pb.box, []
    if s["cushion_cm"] > 0:
        steps.append(f"Lay a {s['cushion_cm']:g} cm cushion layer on the bottom of the box.")
    groups: dict = {}
    for p in pb.placements:
        if p.wrap != "none":
            key = (p.wrap, p.item.split(" #")[0])
            groups[key] = groups.get(key, 0) + 1
    for (w, base), n in groups.items():
        steps.append(f"Wrap {base}{f' ×{n}' if n > 1 else ''} in "
                     f"{wraps[w]['label'].lower()}.")
    if pb.bundle:
        bd = pb.bundle
        t = bd["wrap_cm"]
        ox, oy, oz = bd["x"] + t, bd["y"] + t, bd["z"] + t
        L, W = bd["l"] - 2 * t, bd["w"] - 2 * t
        if bd.get("turned_on_side"):
            bl, bw_, bh = bd["build_cm"]
            steps.append(f"Stack the items into one compact block of about {bl:g}×{bw_:g}×{bh:g} cm.")
        else:
            lines = _layer_lines(pb.placements, ox, oy, oz, L, W)
            steps.append("Stack the items into one block (about "
                         f"{L:g}×{W:g}×{bd['h'] - 2 * t:g} cm), " + "; then ".join(lines) + ".")
        steps.append(f"Wrap the whole block in {wraps[bd['wrap']]['label'].lower()}, "
                     "then tape it closed.")
        cx, cy = (bd["x"] + bd["l"] / 2) / b.l, (bd["y"] + bd["w"] / 2) / b.w
        turn = "turned on its side" if bd.get("turned_on_side") else "this way up"
        steps.append(f"Set the wrapped bundle in the box, {_where(cx, cy)}, {turn}.")
    else:
        for i, line in enumerate(_layer_lines(pb.placements, 0, 0, s["cushion_cm"], b.l, b.w)):
            steps.append(line[0].upper() + line[1:] + ".")
    m = pb.metrics or {}
    if m.get("void_litres", 0) > 0.05:
        steps.append(f"Keep the pieces together and fill the remaining gaps (about "
                     f"{m['void_litres']:.0f} L) with paper void fill so nothing can shift.")
    if s["cushion_cm"] > 0:
        steps.append(f"Add a {s['cushion_cm']:g} cm cushion on top, then close and tape.")
    else:
        steps.append("Close and tape.")
    return steps


def _make_bundle(flat: list[Item], s: dict):
    """Stack every piece into one compact, upright block and wrap it."""
    wraps = _wrap_types(s)
    wp = wraps.get(s["bundle_wrap"])
    if wp is None:
        raise ValueError(f"Unknown bundle_wrap '{s['bundle_wrap']}'. Use one of {sorted(wraps)}")
    placed, unplaced, wt = pack_into(Box("probe", 1000, 1000, 1000, 0, 1e9), flat, 0,
                                     s["min_support"])
    ex = max(p.x + p.l for p in placed)
    ey = max(p.y + p.w for p in placed)
    ez = max(p.z + p.h for p in placed)
    if not any(i.this_side_up for i in flat):
        # Lay the block flat (longest side along x, shortest vertical) so it is easy to stack.
        dims = (ex, ey, ez)
        order = sorted(range(3), key=lambda a: -dims[a])
        placed = [Placement(q.item, *[(q.x, q.y, q.z)[a] for a in order],
                            *[(q.l, q.w, q.h)[a] for a in order], q.wrap, q.wrap_cm,
                            q.wrap_cost, q.wrap_co2, q.core) for q in placed]
        ex, ey, ez = (dims[a] for a in order)
    t = wp["thickness_cm"]
    area = 2 * (ex * ey + ex * ez + ey * ez) / 10_000 * wp["area_factor"]
    wkg = area * wp["kg_per_m2"]
    info = {"wrap": s["bundle_wrap"], "wrap_cm": t, "core": [ex, ey, ez],
            "wrap_m2": round(area, 3), "wrap_cost": area * wp["cost_per_m2"],
            "wrap_co2": wkg * wp["co2_per_kg"], "wrap_kg": wkg}
    upright = any(i.this_side_up for i in flat)
    unit = Item("Bundle", ex + 2 * t, ey + 2 * t, ez + 2 * t, wt + wkg, 1, upright,
                s["bundle_wrap"], (ex, ey, ez), t, area,
                info["wrap_cost"] + sum(i.wrap_cost for i in flat),
                info["wrap_co2"] + sum(i.wrap_co2 for i in flat))
    return unit, placed, info


def _unbundle(pb: PackedBox, inner: list[Placement], info: dict) -> None:
    """Replace the single bundle placement with the pieces inside it."""
    p = pb.placements[0]
    t = info["wrap_cm"]
    core = info["core"]
    # which original block axis ended up along box x, y, z (bundle may be turned)
    perm = next(pr for pr in permutations(range(3))
                if all(abs(core[pr[i]] + 2 * t - d) < 1e-6 for i, d in enumerate((p.l, p.w, p.h))))
    pieces = []
    for q in inner:
        pos, size = (q.x, q.y, q.z), (q.l, q.w, q.h)
        np_ = [pos[perm[i]] for i in range(3)]
        ns = [size[perm[i]] for i in range(3)]
        pieces.append(Placement(q.item, round(p.x + t + np_[0], 2), round(p.y + t + np_[1], 2),
                                round(p.z + t + np_[2], 2), ns[0], ns[1], ns[2], q.wrap,
                                q.wrap_cm, q.wrap_cost, q.wrap_co2, q.core))
    pb.bundle = {"x": p.x, "y": p.y, "z": p.z, "l": p.l, "w": p.w, "h": p.h,
                 "wrap": info["wrap"], "wrap_cm": t, "wrap_m2": info["wrap_m2"],
                 "turned_on_side": perm[2] != 2, "build_cm": [round(v, 1) for v in core]}
    pb.placements = pieces


def _custom_box_cost(l, w, h, boxes: list[Box]) -> float:
    """Estimate a custom box's price from catalog price per m² of board."""
    def area(b): return 2 * (b.l * b.w + b.l * b.h + b.w * b.h)
    rate = sum(b.cost / area(b) for b in boxes) / len(boxes)
    return round(rate * 2 * (l * w + l * h + w * h) * 1.15, 2)  # +15% custom premium


def optimize(items, boxes=None, settings: dict | None = None,
             current_box: str | None = None, top_n: int = 5) -> dict:
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    items = _coerce_items(items)
    boxes = _coerce_boxes(boxes)
    pieces = _expand(items, s)
    pads = _pads(s)
    inner = binfo = None
    flat = pieces
    if s.get("bundle_wrap", "none") != "none" and pieces:
        unit, inner, binfo = _make_bundle(pieces, s)
        flat = [unit]
    items_vol = sum(i.volume for i in flat)
    total_w = sum(i.weight for i in flat)

    def finish(pb: PackedBox) -> PackedBox:
        if binfo and pb.placements:
            _unbundle(pb, inner, binfo)
        return pb

    # ---- single-box candidates ------------------------------------------- #
    # Cost and CO2e of every box are known before packing, so boxes are tried
    # best-score first and the search stops once top_n boxes have fitted.
    wrap_tot = (sum(i.wrap_cost for i in flat), sum(i.wrap_co2 for i in flat))
    pre = []
    for b in boxes:
        if b.volume < items_vol or total_w > b.max_weight or not _dims_fit(b, flat, pads):
            continue
        pre.append((b, evaluate(PackedBox(b, [], total_w), items_vol, s, wrap_tot)))
    ref = (min(m["_raw"][0] for _, m in pre), min(m["_raw"][1] for _, m in pre)) if pre else None
    pre.sort(key=lambda bm: _objective(bm[1], s, ref))
    candidates, attempts = [], 0
    for b, m in pre:
        attempts += 1
        placed, unplaced, wt = pack_into(b, flat, pads, s["min_support"])
        if unplaced:
            continue
        pb = PackedBox(b, placed, wt)
        pb.metrics = m
        candidates.append(finish(pb))
        if len(candidates) >= top_n:
            break

    # ---- right-sized custom box ------------------------------------------ #
    big = Box("probe", 1000, 1000, 1000, 0, 1e9)
    placed, unplaced, wt = pack_into(big, flat, 0, s["min_support"])
    custom = None
    if not unplaced and placed:
        ex = max(p.x + p.l for p in placed)
        ey = max(p.y + p.w for p in placed)
        ez = max(p.z + p.h for p in placed)
        ps, pt = pads
        cl, cw, ch = round(ex + 2 * ps, 1), round(ey + 2 * ps, 1), round(ez + 2 * pt, 1)
        cb = Box(f"Custom {cl}×{cw}×{ch}", cl, cw, ch,
                 _custom_box_cost(cl, cw, ch, boxes), 1e9, custom=True)
        # The probe layout fits by construction: shift it by the padding.
        cp = [Placement(p.item, p.x + ps, p.y + ps, p.z + pt, p.l, p.w, p.h, p.wrap,
                        p.wrap_cm, p.wrap_cost, p.wrap_co2, p.core) for p in placed]
        custom = PackedBox(cb, cp, wt)
        custom.metrics = evaluate(custom, items_vol, s)
        finish(custom)

    result: dict = {
        "settings": s,
        "summary": {"items": len(pieces), "items_volume_l": round(items_vol / 1000, 2),
                    "items_weight_kg": round(total_w, 2)},
        "search": {"boxes_possible": len(pre), "boxes_packed": attempts},
    }
    if binfo:
        result["summary"]["bundle_cm"] = [round(v + 2 * binfo["wrap_cm"], 1)
                                          for v in binfo["core"]]

    if candidates:
        best = candidates[0]
        result["recommendation"] = _pb_out(best)
        result["recommendation"]["instructions"] = packing_instructions(best, s)
        result["alternatives"] = [_clean(c.metrics) for c in candidates[1:top_n]]
    else:
        result["recommendation"] = None
        if binfo:
            result["bundle_note"] = ("The wrapped bundle is larger than every carton, so the "
                                     "items are split across cartons and not bundled.")
            s = {**s, "bundle_wrap": "none"}
        result["multi_box"] = _multi_box(pieces, boxes, s)

    if custom:
        result["custom_box"] = _pb_out(custom)
        result["custom_box"]["instructions"] = packing_instructions(custom, s)

    # ---- comparison with the box currently used -------------------------- #
    if current_box:
        cur = next((b for b in boxes if b.name.lower() == current_box.lower()), None)
        if cur is None:
            result["current_box_note"] = f"'{current_box}' not in catalog"
        else:
            fits = (cur.volume >= items_vol and total_w <= cur.max_weight
                    and _dims_fit(cur, flat, pads))
            if fits:
                hit = next((c for c in candidates if c.box is cur), None)
                fits = bool(hit) or not pack_into(cur, flat, pads, s["min_support"])[1]
            cm = _clean(evaluate(PackedBox(cur, [], total_w), items_vol, s, wrap_tot))
            cm["fits"] = fits
            result["current_box"] = cm
            rec = result.get("recommendation")
            if rec:
                r = rec["metrics"]
                result["savings_vs_current"] = {
                    "cost": round(cm["cost"]["total"] - r["cost"]["total"], 2),
                    "co2_kg": round(cm["co2_kg"]["total"] - r["co2_kg"]["total"], 3),
                    "board_kg": round(cm["board_kg"] - r["board_kg"], 3),
                    "void_litres": round(cm["void_litres"] - r["void_litres"], 2),
                    "pct_cost": round(100 * (1 - r["cost"]["total"] / cm["cost"]["total"]), 1),
                }
    return result


def _pb_out(pb: PackedBox) -> dict:
    return {"metrics": _clean(pb.metrics), "bundle": pb.bundle,
            "placements": [{k: (list(v) if isinstance(v, tuple) else v)
                            for k, v in asdict(p).items()} for p in pb.placements]}


def _multi_box(flat: list[Item], boxes: list[Box], s: dict) -> dict:
    """Greedy split: repeatedly pick the box with the lowest cost per litre packed."""
    remaining = list(flat)
    shipments = []
    guard = 0
    while remaining and guard < 50:
        guard += 1
        best = None
        for b in boxes:
            placed, unplaced, wt = pack_into(b, remaining, _pads(s),
                                             s["min_support"], allow_partial=True)
            if not placed:
                continue
            names = {p.item for p in placed}
            packed_items = [i for i in remaining if i.name in names]
            vol = sum(i.volume for i in packed_items)
            pb = PackedBox(b, placed, wt)
            pb.metrics = evaluate(pb, vol, s)
            score = _objective(pb.metrics, s) / vol
            if not unplaced:  # finishing in one box: prefer cheapest absolute
                score = -1e9 + _objective(pb.metrics, s)
            if best is None or score < best[0]:
                best = (score, pb, names)
        if best is None:
            return {"error": "Some items are larger or heavier than every box",
                    "unpackable": [i.name for i in remaining]}
        _, pb, names = best
        out = _pb_out(pb)
        out["instructions"] = packing_instructions(pb, s)
        shipments.append(out)
        remaining = [i for i in remaining if i.name not in names]
    return {"boxes": shipments, "totals": _sum_metrics([b["metrics"] for b in shipments])}


def list_wraps() -> dict:
    return WRAP_TYPES


def list_boxes() -> list[dict]:
    return [{"name": n, "l": l, "w": w, "h": h, "cost": c, "max_weight": mw}
            for n, l, w, h, c, mw in DEFAULT_BOXES]
