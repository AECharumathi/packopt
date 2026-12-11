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

from dataclasses import dataclass, field, asdict, replace
from itertools import permutations
from typing import Iterable

# --------------------------------------------------------------------------- #
# Defaults – every one of these can be overridden per request.
# --------------------------------------------------------------------------- #
DEFAULT_SETTINGS = {
    "padding_cm": 1.0,            # clearance on the four sides
    "cushion_cm": 1.0,            # cushion layer under the bottom and over the top
    "bundle_wrap": "none",        # wrap ALL items together as one parcel: none|paper|bubble|bubble2
    "clearance_cm": 2.5,          # extra space kept around fragile and irregular items
                                  # (plus side gap and wrap: about 4 cm from the walls)
    "soft_compress": 0.3,         # soft items can be pressed down by this share of their height
    "double_box": False,          # put orders with fragile items in a box inside a box
    "double_gap_cm": 5.0,         # cushion between the inner and the outer box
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

SHAPES = {
    "rigid":     "Rigid (boxes, books, electronics)",
    "soft":      "Soft (clothing, textiles) — can be pressed down, fits mailers",
    "round":     "Round (bottles, jars, tubes)",
    "fragile":   "Fragile (pottery, glass) — bubble wrap, clearance, nothing on top",
    "irregular": "Irregular (statues, odd shapes) — clearance, nothing on top",
}
DOUBLE_NOTE = ("No box in the catalog can hold the inner box with the gap all round, "
               "so the order ships in a single box.")
ROUND_FILL = 0.7853981633974483   # π/4: a cylinder fills this share of its bounding block

# Mailers: kind, material kg per mailer, kg CO2e per kg of material.
# Poly mailers take soft items only; padded mailers take soft and small rigid items.
DEFAULT_BOXES = [
    # name, inner L, W, H (cm), unit cost, max load kg[, kind, material kg, kg CO2e per kg]
    ("Poly mailer S",   25, 35,  5, 0.12,  2, "poly_mailer", 0.018, 2.5),
    ("Poly mailer L",   40, 50,  8, 0.20,  4, "poly_mailer", 0.035, 2.5),
    ("Padded mailer",   22, 32,  4, 0.45,  2, "padded_mailer", 0.060, 1.1),
    ("XS mailer box",   15, 10,  5, 0.25,  2),
    ("S mailer box",    22, 16,  6, 0.32,  3),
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
    shape: str = "rigid"         # key of SHAPES
    compress: float | None = None  # soft items: share of height that can be pressed out
    soft_c: float = 0.0          # set by _expand
    clr: float = 0.0             # clearance kept around the piece (set by _expand)
    fill_vol: float = 0.0        # volume that really fills the box (set by _expand)
    wrap_auto: bool = False

    @property
    def volume(self) -> float:
        return self.l * self.w * self.h

    @property
    def no_top(self) -> bool:
        return self.shape in ("fragile", "irregular")


@dataclass
class Box:
    name: str
    l: float
    w: float
    h: float
    cost: float
    max_weight: float = 30.0
    custom: bool = False
    kind: str = "box"            # box | poly_mailer | padded_mailer
    material_kg: float = 0.0     # mailers: weight of the mailer itself
    material_co2: float = 0.0    # mailers: kg CO2e per kg of material

    @property
    def mailer(self) -> bool:
        return self.kind != "box"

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
    shape: str = "rigid"
    clr: float = 0.0
    pressed: bool = False


@dataclass
class PackedBox:
    box: Box
    placements: list[Placement] = field(default_factory=list)
    weight: float = 0.0
    metrics: dict = field(default_factory=dict)
    bundle: dict | None = None    # outer wrap around all items, when bundled
    outer: Box | None = None      # outer box when double-boxed


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #
EPS = 1e-6


def _base_orientations(it: Item) -> list[tuple[float, float, float]]:
    if it.this_side_up:
        dims = {(it.l, it.w, it.h), (it.w, it.l, it.h)}
    else:
        dims = set(permutations((it.l, it.w, it.h)))
    return sorted(dims)


def _orientations(it: Item) -> list[tuple[float, float, float]]:
    """Allowed rotations; soft items may also be pressed down by up to soft_c."""
    base = _base_orientations(it)
    if it.soft_c <= 0:
        return base
    k = 1 - it.soft_c
    return sorted(set(base) | {(l, w, h * k) for (l, w, h) in base})


def _overlap(r, x, y, z, l, w, h) -> bool:
    return (x < r[0] + r[3] - EPS and r[0] < x + l - EPS and
            y < r[1] + r[4] - EPS and r[1] < y + w - EPS and
            z < r[2] + r[5] - EPS and r[2] < z + h - EPS)


def _inside(r, x, y, z) -> bool:
    return (r[0] - EPS < x < r[0] + r[3] - EPS and r[1] - EPS < y < r[1] + r[4] - EPS
            and r[2] - EPS < z < r[2] + r[5] - EPS)


def _support_ratio(raw, x, y, z, l, w) -> float:
    """Share of the base resting on items below; -1 if it would rest on a no-top item."""
    if z < EPS:
        return 1.0
    area = 0.0
    for (px, py, pz, pl, pw, ph, no_top) in raw:
        if abs(pz + ph - z) < EPS:
            ox = min(x + l, px + pl) - max(x, px)
            oy = min(y + w, py + pw) - max(y, py)
            if ox > EPS and oy > EPS:
                if no_top:
                    return -1.0        # nothing may rest on fragile / irregular items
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


def _soft_last(order: list[Item]) -> list[Item]:
    """Soft items go in last so they fill the gaps between rigid ones."""
    return [i for i in order if i.soft_c <= 0] + [i for i in order if i.soft_c > 0]


def _orderings(items: list[Item], restarts: bool = True):
    """(order, flip) pairs. flip=True prefers the other rotation when two are equally good."""
    for key in _ORDERS:
        yield _soft_last(sorted(items, key=key, reverse=True)), False
    if restarts and len(items) <= RESTART_MAX_PIECES:
        for key in _ORDERS:
            yield _soft_last(sorted(items, key=key, reverse=True)), True
        for k in range(RESTARTS):
            rnd = _rand(1234 + 7919 * k)
            keys = [i.volume * (0.7 + 0.6 * next(rnd)) for i in items]
            idx = sorted(range(len(items)), key=lambda j: keys[j], reverse=True)
            yield _soft_last([items[j] for j in idx]), k % 2 == 1


def pack_into(box: Box, items: list[Item], padding: float, min_support: float,
              allow_partial: bool = False):
    """Try several item orderings; keep the result that places the most volume.

    Three fixed orderings first; for small orders, a few seeded random
    orderings follow when none of those fitted everything.
    """
    best = None
    for ordered, flip in _orderings(items, restarts=not allow_partial):
        res = _pack_once(box, ordered, padding, min_support, allow_partial, flip)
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
        lo, size = r[:3], r[3:6]
        if (lo[a] - EPS <= pt[a] < lo[a] + size[a] - EPS and
                lo[b] - EPS <= pt[b] < lo[b] + size[b] - EPS):
            face = lo[c] + size[c]
            if face <= pt[c] + EPS and face > lim:
                lim = face
    q = list(pt)
    q[c] = lim
    return tuple(q)


def _pack_once(box: Box, items: list[Item], padding: float, min_support: float,
               allow_partial: bool = False, flip: bool = False
               ) -> tuple[list[Placement], list[Item], float]:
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
            if flip:
                orients = orients[::-1]
            mn = min(it.l, it.w, it.h) * (1 - it.soft_c)   # smallest side any rotation can have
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
        raw.append((x, y, z, l, w, h, it.no_top))
        pressed = it.soft_c > 0 and (l, w, h) not in _base_orientations(it)
        out.append(Placement(it.name, round(x + ps, 2), round(y + ps, 2),
                             round(z + pt, 2), l, w, h, it.wrap, it.wrap_cm,
                             it.wrap_cost, it.wrap_co2, it.core, it.shape, it.clr, pressed))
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
    t = 0.1 if b.mailer else s["wall_thickness_cm"]
    # A mailer is measured as filled, not at its full capacity.
    h = b.h
    if b.mailer and pb.placements:
        h = min(b.h, max(p.z + p.h for p in pb.placements))
    oL, oW, oH = b.l + 2 * t, b.w + 2 * t, h + 2 * t
    outer_vol = oL * oW * oH
    dim_weight = outer_vol / s["dim_divisor"]
    billable = max(pb.weight, dim_weight)
    # A mailer closes around its contents, so it needs no void fill.
    void_l = 0.0 if b.mailer else max(b.volume - items_volume, 0) / 1000.0

    if b.mailer:
        board_kg, material_kg = 0.0, b.material_kg
        co2_board = material_kg * b.material_co2
    else:
        # Regular slotted carton blank ≈ (2L+2W+tab) × (H + W) ; tab ≈ 3.5 cm
        blank_m2 = ((2 * oL + 2 * oW + 3.5) * (oH + oW)) / 10_000
        board_kg = material_kg = blank_m2 * s["board_gsm"] / 1000
        co2_board = board_kg * s["co2_per_kg_board"]
    box_cost = b.cost
    fill_cost = void_l * s["void_fill_per_litre"]
    ship_cost = s["ship_base"] + s["ship_per_kg"] * billable
    co2_ship = billable * s["distance_km"] * s["co2_per_kg_km"]
    if wrap is None:
        wrap = (sum(p.wrap_cost for p in pb.placements), sum(p.wrap_co2 for p in pb.placements))
    wrap_cost, wrap_co2 = wrap

    return {
        "box": b.name,
        "kind": b.kind,
        "material": {"box": "corrugate", "poly_mailer": "LDPE film",
                     "padded_mailer": "paper"}.get(b.kind, b.kind),
        "material_kg": round(material_kg, 3),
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
        "_raw_ship": ship_cost, "_raw_co2ship": co2_ship, "_raw_wrap": (wrap_cost, wrap_co2),
    }


def _double(inner: dict, outer: dict) -> dict:
    """Combine the metrics of an inner box packed inside an outer box."""
    m = dict(inner)
    m.update({
        "outer_box": outer["box"], "double_boxed": True,
        "inner_void_litres": inner["void_litres"],
        "outer_cm": outer["outer_cm"], "dim_kg": outer["dim_kg"],
        "billable_kg": outer["billable_kg"], "dim_weight_applies": outer["dim_weight_applies"],
        "board_kg": round(inner["board_kg"] + outer["board_kg"], 3),
        "material_kg": round(inner["material_kg"] + outer["material_kg"], 3),
        "void_litres": round(inner["void_litres"] + outer["void_litres"], 2),
    })
    c = {k: inner["cost"][k] for k in ("void_fill", "wrap")}
    m["cost"] = {
        "box": round(inner["cost"]["box"] + outer["cost"]["box"], 2),
        "void_fill": round(c["void_fill"] + outer["cost"]["void_fill"], 2),
        "wrap": c["wrap"], "shipping": outer["cost"]["shipping"],
    }
    raw_cost = inner["_raw"][0] - inner["_raw_ship"] + outer["_raw"][0] - outer["_raw_wrap"][0]
    m["cost"]["total"] = round(raw_cost, 2)
    m["co2_kg"] = {
        "packaging": round(inner["co2_kg"]["packaging"] + outer["co2_kg"]["packaging"], 3),
        "wrap": inner["co2_kg"]["wrap"], "transport": outer["co2_kg"]["transport"],
    }
    raw_co2 = inner["_raw"][1] - inner["_raw_co2ship"] + outer["_raw"][1] - outer["_raw_wrap"][1]
    m["co2_kg"]["total"] = round(raw_co2, 3)
    m["_raw"] = (raw_cost, raw_co2)
    return m


def _outer_box(inner_box: Box, inner_m: dict, boxes: list[Box], s: dict, weight: float,
               ref: tuple | None):
    """Best catalog box that holds the inner box with double_gap_cm all round."""
    g = s["double_gap_cm"]
    t = s["wall_thickness_cm"]
    outer_dims = (inner_box.l + 2 * t, inner_box.w + 2 * t, inner_box.h + 2 * t)
    need = sorted(d + 2 * g for d in outer_dims)
    best = None
    for o in boxes:
        if o.mailer or o is inner_box or weight > o.max_weight:
            continue
        if any(have + EPS < want for have, want in zip(sorted((o.l, o.w, o.h)), need)):
            continue
        om = evaluate(PackedBox(o, [], weight), _vol(outer_dims), s, (0.0, 0.0))
        m = _double(inner_m, om)
        score = _objective(m, s, ref)
        if best is None or score < best[0]:
            best = (score, o, m)
    return (best[1], best[2]) if best else (None, None)


def _vol(d) -> float:
    return d[0] * d[1] * d[2]


def _objective(m: dict, s: dict, ref: tuple | None = None) -> float:
    """Score to minimise. ref = (lowest cost, lowest CO2e) among the candidate
    boxes, so "balanced" weighs both relative to the best achievable."""
    cost, co2 = m["_raw"]
    if s["objective"] == "co2":
        return co2
    if s["objective"] == "balanced" and ref:
        return cost / max(ref[0], EPS) + co2 / max(ref[1], EPS)
    return cost


def _pads_for(b: Box, s: dict) -> tuple:
    """Side gap and top/bottom cushion; a mailer wraps tightly so it needs neither."""
    return (0.0, 0.0) if b.mailer else (s["padding_cm"], s["cushion_cm"])


def _eligible(b: Box, pieces: list[Item]) -> bool:
    if b.kind == "poly_mailer":
        return all(i.shape == "soft" for i in pieces)
    if b.kind == "padded_mailer":
        return all(i.shape in ("soft", "rigid") for i in pieces)
    return True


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
        "material_kg": round(sum(m["material_kg"] for m in ms), 3),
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
            wrap=str(r.get("wrap", "none")),
            shape=str(r.get("shape", "rigid")),
            compress=None if r.get("compress") is None else float(r["compress"])))
    return out


def _coerce_boxes(raw) -> list[Box]:
    if raw is None:
        raw = list_boxes()
    out = []
    for r in raw:
        if isinstance(r, Box):
            out.append(r)
            continue
        kind = str(r.get("kind", "box"))
        if kind not in ("box", "poly_mailer", "padded_mailer"):
            raise ValueError(f"Unknown box kind '{kind}'. Use box, poly_mailer or padded_mailer")
        out.append(Box(
            name=r["name"], l=float(r["l"]), w=float(r["w"]), h=float(r["h"]),
            cost=float(r.get("cost", 0)), max_weight=float(r.get("max_weight", 30)),
            kind=kind, material_kg=float(r.get("material_kg", 0)),
            material_co2=float(r.get("material_co2", 0))))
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
        if it.shape not in SHAPES:
            raise ValueError(f"Unknown shape '{it.shape}'. Use one of {sorted(SHAPES)}")
        wrap, auto = it.wrap, False
        if it.shape == "fragile" and wrap in ("none", "paper"):
            wrap, auto = "bubble", True           # fragile items always get bubble wrap
        wp = wraps.get(wrap)
        if wp is None:
            raise ValueError(f"Unknown wrap '{wrap}'. Use one of {sorted(wraps)}")
        t = wp["thickness_cm"]
        clr = s["clearance_cm"] if it.shape in ("fragile", "irregular") else 0.0
        soft_c = 0.0
        if it.shape == "soft":
            soft_c = s["soft_compress"] if it.compress is None else it.compress
            soft_c = min(max(soft_c, 0.0), 0.6)
        area_m2 = 2 * (it.l * it.w + it.l * it.h + it.w * it.h) / 10_000 * wp["area_factor"]
        wkg = area_m2 * wp["kg_per_m2"]
        wl, ww, wh = it.l + 2 * t, it.w + 2 * t, it.h + 2 * t
        fill = wl * ww * wh * (ROUND_FILL if it.shape == "round" else 1.0)
        for i in range(it.qty):
            nm = f"{it.name}" + (f" #{i+1}" if it.qty > 1 else "")
            seen[nm] = seen.get(nm, 0) + 1
            if seen[nm] > 1:
                nm = f"{nm} ({seen[nm]})"
            flat.append(Item(
                nm, wl + 2 * clr, ww + 2 * clr, wh + 2 * clr, it.weight + wkg, 1,
                it.this_side_up, wrap, (it.l, it.w, it.h), t, area_m2,
                area_m2 * wp["cost_per_m2"], wkg * wp["co2_per_kg"],
                shape=it.shape, compress=it.compress, soft_c=soft_c, clr=clr,
                fill_vol=fill, wrap_auto=auto))
    flat.sort(key=lambda i: (i.volume, max(i.l, i.w, i.h), i.weight), reverse=True)
    return flat


def _pads(s: dict) -> tuple:
    return (s["padding_cm"], s["cushion_cm"])


_POS_X = ("left", "centre", "right")
_POS_Y = ("back", "middle", "front")


def _pose(p: Placement) -> str:
    if not p.core:
        return ""
    if p.pressed:
        return "pressed flat"
    l, w, h = p.core
    ph = p.h - 2 * p.wrap_cm - 2 * p.clr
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
    cushion = _pads_for(b, s)[1]
    if cushion > 0:
        steps.append(f"Lay a {cushion:g} cm cushion layer on the bottom of the box.")
    groups: dict = {}
    for p in pb.placements:
        if p.wrap != "none":
            key = (p.wrap, p.item.split(" #")[0])
            groups[key] = groups.get(key, 0) + 1
    for (w, base), n in groups.items():
        why = " (fragile items always get bubble wrap)" if any(
            q.shape == "fragile" and q.item.split(" #")[0] == base for q in pb.placements) else ""
        steps.append(f"Wrap {base}{f' ×{n}' if n > 1 else ''} in "
                     f"{wraps[w]['label'].lower()}{why}.")
    careful = sorted({p.item.split(" #")[0] for p in pb.placements if p.clr > 0})
    if careful:
        c = max(p.clr for p in pb.placements)
        steps.append(f"Keep {', '.join(careful)} at least {c:g} cm from the walls and from "
                     "other items, fill that space with cushioning, and put nothing on top.")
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
        for i, line in enumerate(_layer_lines(pb.placements, 0, 0, cushion, b.l, b.w)):
            steps.append(line[0].upper() + line[1:] + ".")
    m = pb.metrics or {}
    if b.mailer:
        steps.append("Press out the air and seal the mailer.")
        return steps
    void = m.get("inner_void_litres", m.get("void_litres", 0))
    if void > 0.05:
        steps.append(f"Keep the pieces together and fill the remaining gaps (about "
                     f"{void:.0f} L) with paper void fill so nothing can shift.")
    if cushion > 0:
        steps.append(f"Add a {cushion:g} cm cushion on top, then close and tape.")
    else:
        steps.append("Close and tape.")
    if pb.outer is not None:
        g = s["double_gap_cm"]
        steps.append(f"Put the closed box inside the {pb.outer.name} box on a {g:g} cm cushion, "
                     f"fill the {g:g} cm gap on every side and on top, then close and tape.")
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
        placed = [replace(q, x=[q.x, q.y, q.z][order[0]], y=[q.x, q.y, q.z][order[1]],
                          z=[q.x, q.y, q.z][order[2]], l=[q.l, q.w, q.h][order[0]],
                          w=[q.l, q.w, q.h][order[1]], h=[q.l, q.w, q.h][order[2]])
                  for q in placed]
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
                info["wrap_co2"] + sum(i.wrap_co2 for i in flat),
                shape="bundle", fill_vol=(ex + 2 * t) * (ey + 2 * t) * (ez + 2 * t))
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
        pieces.append(replace(q, x=round(p.x + t + np_[0], 2), y=round(p.y + t + np_[1], 2),
                              z=round(p.z + t + np_[2], 2), l=ns[0], w=ns[1], h=ns[2]))
    pb.bundle = {"x": p.x, "y": p.y, "z": p.z, "l": p.l, "w": p.w, "h": p.h,
                 "wrap": info["wrap"], "wrap_cm": t, "wrap_m2": info["wrap_m2"],
                 "turned_on_side": perm[2] != 2, "build_cm": [round(v, 1) for v in core]}
    pb.placements = pieces


def _custom_box_cost(l, w, h, boxes: list[Box]) -> float:
    """Estimate a custom box's price from catalog price per m² of board."""
    def area(b): return 2 * (b.l * b.w + b.l * b.h + b.w * b.h)
    cartons = [b for b in boxes if not b.mailer] or boxes
    rate = sum(b.cost / area(b) for b in cartons) / len(cartons)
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
    items_vol = sum(i.fill_vol for i in flat)                 # what really fills the box
    min_vol = sum(i.volume * (1 - i.soft_c) for i in flat)     # smallest space it could need
    total_w = sum(i.weight for i in flat)
    double = bool(s["double_box"]) and any(i.shape == "fragile" for i in pieces)

    def finish(pb: PackedBox) -> PackedBox:
        if binfo and pb.placements:
            _unbundle(pb, inner, binfo)
        return pb

    # ---- single-box candidates ------------------------------------------- #
    # Cost and CO2e of every box are known before packing, so boxes are tried
    # best-score first and the search stops once top_n boxes have fitted.
    wrap_tot = (sum(i.wrap_cost for i in flat), sum(i.wrap_co2 for i in flat))
    boxes_ok = [b for b in boxes if _eligible(b, pieces)]
    pre = []
    for b in boxes_ok:
        if (b.volume < min_vol or total_w > b.max_weight
                or not _dims_fit(b, flat, _pads_for(b, s))):
            continue
        pre.append((b, evaluate(PackedBox(b, [], total_w), items_vol, s, wrap_tot)))
    outers, double_note = {}, None
    if double:
        ref0 = (min(m["_raw"][0] for _, m in pre), min(m["_raw"][1] for _, m in pre)) if pre else None
        kept = []
        for b, m in pre:
            o, dm = _outer_box(b, m, boxes, s, total_w, ref0)
            if o is not None:
                outers[b.name] = o
                kept.append((b, dm))
        if kept or not pre:
            pre = kept
        else:
            double = False
            double_note = DOUBLE_NOTE
    ref = (min(m["_raw"][0] for _, m in pre), min(m["_raw"][1] for _, m in pre)) if pre else None
    pre.sort(key=lambda bm: _objective(bm[1], s, ref))
    candidates, attempts = [], 0
    # Cartons: price is exact before packing, so stop once top_n have fitted.
    for b, m in pre:
        if b.mailer:
            continue
        attempts += 1
        placed, unplaced, wt = pack_into(b, flat, _pads_for(b, s), s["min_support"])
        if unplaced:
            continue
        pb = PackedBox(b, placed, wt, outer=outers.get(b.name))
        pb.metrics = m
        candidates.append(finish(pb))
        if len(candidates) >= top_n:
            break
    # Mailers: billed at their filled height, known only after packing, so every
    # eligible mailer is packed and then ranked together with the cartons.
    for b, _ in pre:
        if not b.mailer:
            continue
        attempts += 1
        placed, unplaced, wt = pack_into(b, flat, (0.0, 0.0), s["min_support"])
        if unplaced:
            continue
        pb = PackedBox(b, placed, wt)
        pb.metrics = evaluate(pb, items_vol, s, wrap_tot)
        candidates.append(finish(pb))
    candidates.sort(key=lambda c: _objective(c.metrics, s, ref))
    candidates = candidates[:top_n]
    if double and not candidates:
        # The items fit no inner box that also has an outer box: ship single-boxed.
        res = optimize(items, boxes, {**s, "double_box": False}, current_box, top_n)
        res["double_box_note"] = DOUBLE_NOTE
        return res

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
        cp = [replace(p, x=p.x + ps, y=p.y + ps, z=p.z + pt) for p in placed]
        custom = PackedBox(cb, cp, wt)
        custom.metrics = evaluate(custom, items_vol, s)
        if double:
            o, dm = _outer_box(cb, custom.metrics, boxes, s, total_w, ref)
            if o is not None:
                custom.outer, custom.metrics = o, dm
        finish(custom)

    result: dict = {
        "settings": s,
        "summary": {"items": len(pieces), "items_volume_l": round(items_vol / 1000, 2),
                    "items_weight_kg": round(total_w, 2)},
        "search": {"boxes_possible": len(pre), "boxes_packed": attempts},
    }
    if double_note:
        result["double_box_note"] = double_note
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
        result["multi_box"] = _multi_box(pieces, boxes_ok, s)

    if custom:
        result["custom_box"] = _pb_out(custom)
        result["custom_box"]["instructions"] = packing_instructions(custom, s)

    # ---- comparison with the box currently used -------------------------- #
    if current_box:
        cur = next((b for b in boxes if b.name.lower() == current_box.lower()), None)
        if cur is None:
            result["current_box_note"] = f"'{current_box}' not in catalog"
        else:
            cp_ = _pads_for(cur, s)
            fits = (cur.volume >= min_vol and total_w <= cur.max_weight and _eligible(cur, pieces)
                    and _dims_fit(cur, flat, cp_))
            if fits:
                hit = next((c for c in candidates if c.box is cur), None)
                fits = bool(hit) or not pack_into(cur, flat, cp_, s["min_support"])[1]
            cur_pl = []
            if fits and cur.mailer:
                cur_pl = pack_into(cur, flat, cp_, s["min_support"])[0]
            cm = _clean(evaluate(PackedBox(cur, cur_pl, total_w), items_vol, s, wrap_tot))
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
            "outer_box": pb.outer.name if pb.outer else None,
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
            placed, unplaced, wt = pack_into(b, remaining, _pads_for(b, s),
                                             s["min_support"], allow_partial=True)
            if not placed:
                continue
            names = {p.item for p in placed}
            packed_items = [i for i in remaining if i.name in names]
            vol = sum(i.fill_vol for i in packed_items)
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
    out = []
    for row in DEFAULT_BOXES:
        n, l, w, h, c, mw = row[:6]
        d = {"name": n, "l": l, "w": w, "h": h, "cost": c, "max_weight": mw, "kind": "box"}
        if len(row) > 6:
            d.update(kind=row[6], material_kg=row[7], material_co2=row[8])
        out.append(d)
    return out


def list_shapes() -> dict:
    return SHAPES
