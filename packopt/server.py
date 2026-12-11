"""
PackOpt MCP server — exposes the packaging optimizer to Claude (or any MCP client).

Run:  python -m packopt.server          (stdio transport)
"""
from __future__ import annotations

import json
import os
from typing import Literal

try:  # MCP Python SDK v2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # MCP Python SDK v1
    from mcp.server.fastmcp import FastMCP as _Server

from . import products
from .engine import DEFAULT_SETTINGS, list_boxes, list_shapes, list_wraps, optimize

mcp = _Server("packopt")


def _safe(fn):
    """Return input problems (unknown product, bad wrap…) as a readable error."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except (ValueError, KeyError) as e:
            return {"error": str(e).strip("'\"")}
    return wrapper

# Optional: point PACKOPT_BOXES at a JSON file with your own carton catalog:
# [{"name": "...", "l": 30, "w": 20, "h": 10, "cost": 0.4, "max_weight": 10}, ...]
_CATALOG_PATH = os.environ.get("PACKOPT_BOXES")


def _catalog(boxes):
    if boxes:
        return boxes
    if _CATALOG_PATH and os.path.exists(_CATALOG_PATH):
        with open(_CATALOG_PATH) as f:
            return json.load(f)
    return None


@mcp.tool()
@_safe
def optimize_packaging(
    items: list[dict],
    boxes: list[dict] | None = None,
    current_box: str | None = None,
    objective: Literal["cost", "co2", "balanced"] = "cost",
    padding_cm: float = 1.0,
    cushion_cm: float = 1.0,
    bundle_wrap: Literal["none", "paper", "bubble", "bubble2"] = "none",
    double_box: bool = False,
    clearance_cm: float = 2.5,
    distance_km: float = 500,
    settings: dict | None = None,
    include_placements: bool = False,
) -> dict:
    """Find the cheapest / lowest-carbon box for a set of items.

    items: list of {name, l, w, h (cm), weight (kg), qty?, this_side_up?, wrap?, shape?, compress?}
           shape: "rigid" (default) | "soft" (clothing: can be pressed down by
           `compress`, default 0.3, and fits mailers) | "round" (bottles) |
           "fragile" (pottery, glass: bubble wrap, clearance, nothing on top) |
           "irregular" (statues: clearance, nothing on top).
           or {product: "<saved product name or SKU>", qty} to use saved values.
           wrap: "none" | "paper" | "bubble" | "bubble2" (two layers). The wrap
           thickness is added to every side, and its cost, weight and CO2e are counted.
    boxes: optional carton catalog [{name, l, w, h (inner cm), cost, max_weight}];
           defaults to PACKOPT_BOXES file or a built-in 12-box catalog.
    padding_cm: clearance on the four sides; cushion_cm: layer under and over the items.
    bundle_wrap: wrap ALL items together as one parcel (in addition to any per-item wrap).
    double_box: put orders with fragile items in a box inside a second box.
    clearance_cm: space kept around fragile and irregular items.
    current_box: name of the box you use today, to report savings against it.
    objective: "cost" (total landed packaging + shipping), "co2", or "balanced".
    settings: override any of dim_divisor, ship_base, ship_per_kg,
              void_fill_per_litre, board_gsm, co2_per_kg_board, co2_per_kg_km,
              wall_thickness_cm, min_support.
    Returns the recommended box with cost/CO2 breakdown, step-by-step packing
    instructions (wrapping, layer-by-layer placement, cushioning), alternatives, a
    right-sized custom box suggestion, and a multi-box split if nothing fits.
    """
    s = {**(settings or {}), "objective": objective, "padding_cm": padding_cm,
         "cushion_cm": cushion_cm, "bundle_wrap": bundle_wrap,
         "double_box": double_box, "clearance_cm": clearance_cm,
         "distance_km": distance_km}
    res = optimize(products.resolve(items), _catalog(boxes), s, current_box)
    if not include_placements:
        for key in ("recommendation", "custom_box"):
            if res.get(key):
                res[key] = {"metrics": res[key]["metrics"],
                            "instructions": res[key].get("instructions", []),
                            "placements_count": len(res[key]["placements"])}
        if res.get("multi_box", {}).get("boxes"):
            for b in res["multi_box"]["boxes"]:
                b["items"] = [p["item"] for p in b.pop("placements")]
    res.pop("settings", None)
    return res


@mcp.tool()
@_safe
def compare_box(items: list[dict], box_name: str, boxes: list[dict] | None = None) -> dict:
    """Check whether the items fit a specific box and what it would cost vs the best option."""
    res = optimize(products.resolve(items), _catalog(boxes), None, current_box=box_name)
    out = {"current": res.get("current_box"), "note": res.get("current_box_note")}
    if res.get("recommendation"):
        out["best"] = res["recommendation"]["metrics"]
        out["savings_if_switched"] = res.get("savings_vs_current")
    return out


@mcp.tool()
@_safe
def batch_audit(orders: list[dict], boxes: list[dict] | None = None) -> dict:
    """Audit many orders at once: each order is {order_id, items, current_box}.

    Returns per-order recommendation and total savings in cost, CO2e,
    corrugate and void fill — useful for a sustainability report.
    """
    rows, tot = [], {"cost": 0.0, "co2_kg": 0.0, "board_kg": 0.0, "void_litres": 0.0}
    for o in orders:
        r = optimize(products.resolve(o["items"]), _catalog(boxes), None, o.get("current_box"))
        rec = r.get("recommendation")
        row = {"order_id": o.get("order_id"),
               "current": o.get("current_box"),
               "recommended": rec["metrics"]["box"] if rec else "multi-box",
               "savings": r.get("savings_vs_current")}
        if row["savings"]:
            for k in tot:
                tot[k] += row["savings"][k]
        rows.append(row)
    return {"orders": rows, "total_savings": {k: round(v, 3) for k, v in tot.items()}}


@mcp.tool()
def get_box_catalog() -> list[dict]:
    """List the carton catalog in use (inner dimensions in cm, cost, max load kg)."""
    return _catalog(None) or list_boxes()


@mcp.tool()
@_safe
def save_product(name: str, l: float, w: float, h: float, weight: float,
                 this_side_up: bool = False, wrap: str = "none",
                 shape: Literal["rigid", "soft", "round", "fragile", "irregular"] = "rigid",
                 compress: float | None = None,
                 sku: str | None = None, notes: str | None = None) -> dict:
    """Save (or update) a product's dimensions in cm, weight in kg and packing
    preferences, so later orders can list it as {"product": name, "qty": n}.
    shape decides how it is packed (see optimize_packaging)."""
    return products.save({"name": name, "l": l, "w": w, "h": h, "weight": weight,
                          "this_side_up": this_side_up, "wrap": wrap, "shape": shape,
                          "compress": compress, "sku": sku, "notes": notes})


@mcp.tool()
def list_products() -> list[dict]:
    """List saved products."""
    return sorted(products.load().values(), key=lambda r: r["name"].lower())


@mcp.tool()
def delete_product(name: str) -> dict:
    """Delete a saved product by name."""
    return {"deleted": products.delete(name)}


@mcp.tool()
def get_shape_types() -> dict:
    """List item shape types and how each is packed."""
    return list_shapes()


@mcp.tool()
def get_wrap_types() -> dict:
    """List protective wraps: thickness added per side, material use, cost and CO2e factors.
    Override or add your own via settings={"wraps": {"foam": {...}}}."""
    return list_wraps()


@mcp.tool()
def get_default_settings() -> dict:
    """Show the cost and emission assumptions the optimizer uses by default."""
    return DEFAULT_SETTINGS


def main():
    mcp.run()


if __name__ == "__main__":
    main()
