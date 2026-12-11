"""
Regenerate the shared test orders and their expected results.

    python tests/golden/generate.py

Both engines are checked against cases.json:
  * Python:  tests/test_golden.py
  * Web app: tests/web_engine.test.mjs  (node tests/web_engine.test.mjs)

Only regenerate after an intentional change to the packing or cost logic,
then review the diff of cases.json before committing.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from packopt.engine import optimize  # noqa: E402

OUT = Path(__file__).with_name("cases.json")


def summarize(r: dict) -> dict:
    rec = r.get("recommendation")
    exp = {
        "rec": None if not rec else {
            "box": rec["metrics"]["box"],
            "cost": rec["metrics"]["cost"]["total"],
            "wrap": rec["metrics"]["cost"]["wrap"],
            "co2": rec["metrics"]["co2_kg"]["total"],
            "fill": rec["metrics"]["fill_ratio"],
            "bundled": bool(rec.get("bundle")),
            "placements": [[p["item"], p["x"], p["y"], p["z"], p["l"], p["w"], p["h"]]
                           for p in rec["placements"]],
        },
        "alts": [a["box"] for a in r.get("alternatives", [])],
        "custom": r["custom_box"]["metrics"]["inner_cm"] if r.get("custom_box") else None,
        "outer": rec.get("outer_box") if rec else None,
        "multi": [b["metrics"]["box"] for b in r["multi_box"]["boxes"]]
        if r.get("multi_box", {}).get("boxes") else None,
        "current": None,
        "double_note": bool(r.get("double_box_note")),
    }
    if r.get("current_box"):
        exp["current"] = {"fits": r["current_box"]["fits"],
                          "cost": r["current_box"]["cost"]["total"]}
    return exp


def cases() -> list[dict]:
    out = []
    fixed = [
        ("phone accessories", [
            {"name": "Phone case", "l": 18, "w": 10, "h": 2, "weight": .1, "qty": 3},
            {"name": "Charger", "l": 10, "w": 6, "h": 4, "weight": .2, "wrap": "paper"},
            {"name": "USB-C cable", "l": 12, "w": 12, "h": 3, "weight": .08, "qty": 2}], {}, "Medium"),
        ("mugs upright, wrapped", [
            {"name": "Mug", "l": 12, "w": 9, "h": 10, "weight": .35, "qty": 2,
             "this_side_up": True, "wrap": "bubble2"},
            {"name": "Tea tin", "l": 8, "w": 8, "h": 12, "weight": .2, "this_side_up": True,
             "wrap": "paper"}], {}, "Large"),
        ("apparel", [
            {"name": "Folded tee", "l": 30, "w": 22, "h": 2, "weight": .2, "qty": 3},
            {"name": "Hoodie", "l": 32, "w": 26, "h": 6, "weight": .6},
            {"name": "Cap", "l": 20, "w": 18, "h": 12, "weight": .1}], {}, "XL"),
        ("multi-box office", [
            {"name": "Monitor", "l": 70, "w": 45, "h": 15, "weight": 6, "wrap": "bubble"},
            {"name": "Laptop", "l": 38, "w": 27, "h": 4, "weight": 2.2, "qty": 2, "wrap": "bubble"},
            {"name": "Dumbbell", "l": 30, "w": 12, "h": 12, "weight": 10, "qty": 2}], {}, "XXL"),
        ("bundle bubble", [
            {"name": "Mug", "l": 12, "w": 9, "h": 10, "weight": .35, "qty": 2, "this_side_up": True},
            {"name": "Tin", "l": 8, "w": 8, "h": 12, "weight": .2}], {"bundle_wrap": "bubble"}, "Large"),
        ("bundle turned", [
            {"name": "Monitor", "l": 70, "w": 45, "h": 15, "weight": 6},
            {"name": "Laptop", "l": 38, "w": 27, "h": 4, "weight": 2.2, "qty": 2}],
         {"bundle_wrap": "bubble"}, None),
        ("bundle too big", [{"name": "Rug", "l": 75, "w": 55, "h": 45, "weight": 20, "qty": 2}],
         {"bundle_wrap": "paper"}, None),
        ("co2 objective", [{"name": "Book", "l": 24, "w": 16, "h": 3, "weight": .5, "qty": 4}],
         {"objective": "co2"}, "Large"),
        ("balanced objective", [{"name": "Vase", "l": 10, "w": 10, "h": 25, "weight": .8,
                                 "wrap": "bubble2", "this_side_up": True}],
         {"objective": "balanced", "cushion_cm": 2.5}, "Medium"),
        ("dense bricks", [{"name": "Brick", "l": 10, "w": 6, "h": 4, "weight": .1, "qty": 45}],
         {"padding_cm": 0, "cushion_cm": 0}, None),
        ("current box too small", [{"name": "Lamp", "l": 40, "w": 25, "h": 25, "weight": 2}],
         {}, "Shoe box"),
    ]
    shaped = [
        ("soft tees in a poly mailer", [
            {"name": "Tee", "l": 30, "w": 22, "h": 3, "weight": .2, "qty": 3, "shape": "soft"}],
         {}, "Medium"),
        ("soft sweaters pressed into a low box", [
            {"name": "Sweater", "l": 36, "w": 26, "h": 8, "weight": .5, "qty": 3, "shape": "soft",
             "this_side_up": True}], {}, None),
        ("soft with custom compress", [
            {"name": "Duvet", "l": 45, "w": 35, "h": 15, "weight": 1.2, "shape": "soft",
             "compress": .5}], {}, "Large"),
        ("soft plus rigid: padded mailer allowed", [
            {"name": "Socks", "l": 15, "w": 10, "h": 3, "weight": .1, "qty": 2, "shape": "soft"},
            {"name": "Card", "l": 15, "w": 10, "h": .5, "weight": .02}], {}, "Book box"),
        ("fragile vase with books", [
            {"name": "Vase", "l": 12, "w": 12, "h": 25, "weight": 1, "shape": "fragile",
             "this_side_up": True},
            {"name": "Book", "l": 20, "w": 15, "h": 3, "weight": .5, "qty": 4}], {}, "Large"),
        ("fragile double-boxed", [
            {"name": "Bowl", "l": 20, "w": 20, "h": 10, "weight": 1, "shape": "fragile"}],
         {"double_box": True}, "Medium"),
        ("fragile double-boxed, balanced", [
            {"name": "Plate", "l": 26, "w": 26, "h": 3, "weight": .6, "qty": 3, "shape": "fragile"},
            {"name": "Napkin", "l": 20, "w": 20, "h": 1, "weight": .05, "qty": 4, "shape": "soft"}],
         {"double_box": True, "objective": "balanced"}, "XL"),
        ("irregular statue", [
            {"name": "Statue", "l": 18, "w": 14, "h": 32, "weight": 3.5, "shape": "irregular",
             "this_side_up": True, "wrap": "paper"}], {}, "Medium tall"),
        ("round bottles", [
            {"name": "Bottle", "l": 8, "w": 8, "h": 30, "weight": 1.2, "qty": 3, "shape": "round",
             "this_side_up": True, "wrap": "bubble"}], {"objective": "co2"}, "Large"),
        ("mixed shapes bundled", [
            {"name": "Clay vase", "l": 14, "w": 14, "h": 28, "weight": 1.1, "shape": "fragile",
             "this_side_up": True},
            {"name": "Scarf", "l": 30, "w": 20, "h": 3, "weight": .15, "qty": 2, "shape": "soft"}],
         {"bundle_wrap": "bubble"}, None),
        ("clearance setting", [
            {"name": "Figurine", "l": 10, "w": 8, "h": 15, "weight": .4, "shape": "irregular"}],
         {"clearance_cm": 2}, "Shoe box"),
        ("double box falls back to single", [
            {"name": "Clay vase", "l": 14, "w": 14, "h": 28, "weight": 1.1, "shape": "fragile",
             "this_side_up": True},
            {"name": "Stone statue", "l": 18, "w": 14, "h": 32, "weight": 3.5,
             "shape": "irregular", "this_side_up": True}], {"double_box": True}, "Large"),
        ("too big for any mailer", [
            {"name": "Coat", "l": 60, "w": 45, "h": 10, "weight": 1.8, "shape": "soft"}],
         {}, "Poly mailer L"),
    ]
    for name, items, settings, cur in fixed + shaped:
        out.append({"name": name, "items": items, "settings": settings, "current": cur})

    # Orders whose best box is only found by the shuffled attempts (attempt 1, 4 and 6),
    # so any drift in the seeded shuffle between the engines is caught.
    restart_orders = [[{"name": "P0", "l": 20, "w": 3, "h": 7, "weight": 0.2, "qty": 2}, {"name": "P1", "l": 14, "w": 5, "h": 8, "weight": 0.2, "qty": 2}, {"name": "P2", "l": 22, "w": 17, "h": 1, "weight": 0.2, "qty": 3}, {"name": "P3", "l": 7, "w": 9, "h": 12, "weight": 0.2, "qty": 2}], [{"name": "P0", "l": 21, "w": 13, "h": 6, "weight": 0.2, "qty": 3}, {"name": "P1", "l": 18, "w": 6, "h": 11, "weight": 0.2, "qty": 2}, {"name": "P2", "l": 3, "w": 7, "h": 2, "weight": 0.2, "qty": 3}, {"name": "P3", "l": 5, "w": 15, "h": 11, "weight": 0.2, "qty": 3}, {"name": "P4", "l": 25, "w": 12, "h": 6, "weight": 0.2, "qty": 2}, {"name": "P5", "l": 17, "w": 4, "h": 7, "weight": 0.2, "qty": 3}], [{"name": "P0", "l": 3, "w": 14, "h": 4, "weight": 0.2, "qty": 2}, {"name": "P1", "l": 22, "w": 10, "h": 12, "weight": 0.2, "qty": 2}, {"name": "P2", "l": 23, "w": 8, "h": 11, "weight": 0.2, "qty": 3}, {"name": "P3", "l": 24, "w": 15, "h": 6, "weight": 0.2, "qty": 1}, {"name": "P4", "l": 15, "w": 18, "h": 5, "weight": 0.2, "qty": 4}]]
    for k, items in enumerate(restart_orders):
        out.append({"name": f"needs shuffled attempt {k}", "items": items, "settings": {},
                    "current": None})

    rnd = random.Random(2026)
    for k in range(49):
        n = rnd.randint(1, 12 if k < 40 else 45)
        items = []
        for i in range(rnd.randint(1, min(n, 6))):
            items.append({
                "name": f"P{i}", "l": rnd.randint(2, 30), "w": rnd.randint(2, 22),
                "h": rnd.randint(1, 15), "weight": round(rnd.uniform(.05, 3), 2),
                "qty": rnd.randint(1, max(1, n // 3)),
                "this_side_up": rnd.random() < .2,
                "wrap": rnd.choice(["none", "none", "paper", "bubble", "bubble2"]),
                "shape": rnd.choice(["rigid", "rigid", "soft", "round", "fragile", "irregular"])
                if k >= 20 else "rigid"})
            if items[-1]["shape"] == "soft" and rnd.random() < .3:
                items[-1]["compress"] = rnd.choice([.1, .45])
        settings = {}
        if rnd.random() < .25:
            settings["objective"] = rnd.choice(["co2", "balanced"])
        if rnd.random() < .2:
            settings["bundle_wrap"] = rnd.choice(["paper", "bubble"])
        if rnd.random() < .2:
            settings["cushion_cm"] = rnd.choice([0, 2])
        if k >= 20 and rnd.random() < .25:
            settings["double_box"] = True
        if k >= 20 and rnd.random() < .15:
            settings["clearance_cm"] = rnd.choice([2, 6])
        cur = rnd.choice([None, "Medium", "Large", "Shoe box", "XL", "Poly mailer L",
                          "Padded mailer"])
        out.append({"name": f"random {k}", "items": items, "settings": settings, "current": cur})
    return out


def main():
    data = []
    for c in cases():
        r = optimize(c["items"], settings=c["settings"], current_box=c["current"])
        data.append({**c, "expected": summarize(r)})
    OUT.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {len(data)} cases to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
