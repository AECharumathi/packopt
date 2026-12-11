import unittest

from packopt.engine import optimize, pack_into, Box, Item, list_boxes

CARTONS = [b for b in list_boxes() if b["kind"] == "box"]


def no_overlap(pl):
    for i, a in enumerate(pl):
        for b in pl[i + 1:]:
            if (a["x"] < b["x"] + b["l"] - 1e-6 and b["x"] < a["x"] + a["l"] - 1e-6 and
                    a["y"] < b["y"] + b["w"] - 1e-6 and b["y"] < a["y"] + a["w"] - 1e-6 and
                    a["z"] < b["z"] + b["h"] - 1e-6 and b["z"] < a["z"] + a["h"] - 1e-6):
                return False
    return True


class EngineTests(unittest.TestCase):
    def test_small_item_gets_small_box(self):
        r = optimize([{"name": "Ring box", "l": 6, "w": 6, "h": 3, "weight": 0.1}])
        self.assertEqual(r["recommendation"]["metrics"]["box"], "XS mailer box")

    def test_placements_within_box_and_disjoint(self):
        r = optimize([{"name": "A", "l": 10, "w": 8, "h": 5, "weight": 0.3, "qty": 12}])
        rec = r["recommendation"]
        L, W, H = rec["metrics"]["inner_cm"]
        pl = rec["placements"]
        self.assertEqual(len(pl), 12)
        self.assertTrue(no_overlap(pl))
        for p in pl:
            self.assertLessEqual(p["x"] + p["l"], L + 1e-6)
            self.assertLessEqual(p["y"] + p["w"], W + 1e-6)
            self.assertLessEqual(p["z"] + p["h"], H + 1e-6)

    def test_this_side_up_keeps_height(self):
        r = optimize([{"name": "Mug", "l": 12, "w": 9, "h": 10, "weight": 0.35,
                       "qty": 4, "this_side_up": True}])
        for p in r["recommendation"]["placements"]:
            self.assertEqual(p["h"], 10)

    def test_weight_limit_respected(self):
        b = Box("tiny", 30, 30, 30, 1, max_weight=1)
        placed, unplaced, _ = pack_into(b, [Item("Brick", 10, 10, 10, 2)], 1, 0.6)
        self.assertFalse(placed)
        self.assertTrue(unplaced)

    def test_multi_box_when_too_big(self):
        r = optimize([{"name": "Rug", "l": 75, "w": 55, "h": 45, "weight": 20, "qty": 2}])
        self.assertIsNone(r["recommendation"])
        self.assertEqual(len(r["multi_box"]["boxes"]), 2)

    def test_savings_positive_vs_oversized_box(self):
        r = optimize([{"name": "Tee", "l": 30, "w": 22, "h": 2, "weight": 0.2}],
                     current_box="XXL")
        self.assertGreater(r["savings_vs_current"]["cost"], 0)
        self.assertGreater(r["savings_vs_current"]["co2_kg"], 0)

    def test_bubble_wrap_grows_item_and_adds_cost(self):
        plain = optimize([{"name": "Vase", "l": 10, "w": 10, "h": 25, "weight": 0.8}])
        wrapped = optimize([{"name": "Vase", "l": 10, "w": 10, "h": 25, "weight": 0.8,
                             "wrap": "bubble2"}])
        p = wrapped["recommendation"]["placements"][0]
        self.assertAlmostEqual(sorted([p["l"], p["w"], p["h"]])[-1], 27.4)
        self.assertGreater(wrapped["recommendation"]["metrics"]["cost"]["wrap"], 0)
        self.assertGreater(wrapped["recommendation"]["metrics"]["co2_kg"]["wrap"], 0)
        self.assertEqual(plain["recommendation"]["metrics"]["cost"]["wrap"], 0)

    def test_cushion_reserved_top_and_bottom(self):
        r = optimize([{"name": "Book", "l": 24, "w": 16, "h": 3, "weight": 0.5}],
                     boxes=CARTONS, settings={"cushion_cm": 2.5})
        rec = r["recommendation"]
        H = rec["metrics"]["inner_cm"][2]
        for p in rec["placements"]:
            self.assertGreaterEqual(p["z"], 2.5)
            self.assertLessEqual(p["z"] + p["h"], H - 2.5 + 1e-6)
        self.assertTrue(rec["instructions"][0].startswith("Lay a 2.5 cm cushion"))

    def test_unknown_wrap_rejected(self):
        with self.assertRaises(ValueError):
            optimize([{"name": "X", "l": 5, "w": 5, "h": 5, "weight": 1, "wrap": "foam"}])

    def test_bundle_wraps_all_items_together(self):
        items = [{"name": "Mug", "l": 12, "w": 9, "h": 10, "weight": 0.35, "qty": 2,
                  "this_side_up": True},
                 {"name": "Tin", "l": 8, "w": 8, "h": 12, "weight": 0.2}]
        r = optimize(items, settings={"bundle_wrap": "bubble"})
        rec = r["recommendation"]
        b = rec["bundle"]
        self.assertIsNotNone(b)
        self.assertEqual(len(rec["placements"]), 3)
        self.assertTrue(no_overlap(rec["placements"]))
        for p in rec["placements"]:
            self.assertGreaterEqual(p["x"], b["x"] + 0.6 - 1e-6)
            self.assertLessEqual(p["x"] + p["l"], b["x"] + b["l"] - 0.6 + 1e-6)
            self.assertGreaterEqual(p["z"], b["z"] + 0.6 - 1e-6)
            self.assertLessEqual(p["z"] + p["h"], b["z"] + b["h"] - 0.6 + 1e-6)
            if p["item"].startswith("Mug"):
                self.assertEqual(p["h"], 10)          # upright items stay upright
        self.assertGreater(rec["metrics"]["cost"]["wrap"], 0)
        self.assertTrue(any("Wrap the whole block" in st for st in rec["instructions"]))

    def test_bundle_too_big_falls_back_to_split(self):
        r = optimize([{"name": "Rug", "l": 75, "w": 55, "h": 45, "weight": 20, "qty": 2}],
                     settings={"bundle_wrap": "paper"})
        self.assertIn("bundle_note", r)
        self.assertEqual(len(r["multi_box"]["boxes"]), 2)


def _gap(a, b):
    """Smallest distance between two placed blocks along any axis where they don't overlap."""
    d = []
    for p0, s0, p1, s1 in ((a["x"], a["l"], b["x"], b["l"]), (a["y"], a["w"], b["y"], b["w"]),
                           (a["z"], a["h"], b["z"], b["h"])):
        d.append(max(p1 - (p0 + s0), p0 - (p1 + s1)))
    return max(d)


class ShapeTests(unittest.TestCase):
    def test_soft_items_go_in_a_poly_mailer(self):
        r = optimize([{"name": "T-shirt", "l": 30, "w": 22, "h": 3, "weight": .2, "qty": 3,
                       "shape": "soft"}])
        m = r["recommendation"]["metrics"]
        self.assertEqual(m["kind"], "poly_mailer")
        self.assertEqual(m["board_kg"], 0)
        self.assertEqual(m["void_litres"], 0)
        self.assertTrue(any("pressed flat" in s or "seal" in s
                            for s in r["recommendation"]["instructions"]))

    def test_soft_items_can_be_pressed_down(self):
        # 3 sweaters 8 cm thick = 24 cm; a 20 cm high box only works if they compress
        items = [{"name": "Sweater", "l": 36, "w": 26, "h": 8, "weight": .5, "qty": 3,
                  "shape": "soft", "this_side_up": True}]
        box = [{"name": "Low", "l": 40, "w": 30, "h": 22, "cost": 1}]
        self.assertIsNotNone(optimize(items, boxes=box)["recommendation"])
        hard = [dict(items[0], shape="rigid")]
        self.assertIsNone(optimize(hard, boxes=box)["recommendation"])

    def test_one_rigid_item_rules_out_poly_mailers(self):
        r = optimize([{"name": "Tee", "l": 30, "w": 22, "h": 2, "weight": .2, "shape": "soft"},
                      {"name": "Mug", "l": 12, "w": 9, "h": 10, "weight": .35}])
        self.assertNotEqual(r["recommendation"]["metrics"]["kind"], "poly_mailer")

    def test_fragile_gets_bubble_clearance_and_nothing_on_top(self):
        items = [{"name": "Vase", "l": 12, "w": 12, "h": 25, "weight": 1, "shape": "fragile",
                  "this_side_up": True},
                 {"name": "Book", "l": 20, "w": 15, "h": 3, "weight": .5, "qty": 4}]
        r = optimize(items)
        rec = r["recommendation"]
        self.assertEqual(rec["metrics"]["kind"], "box")
        vase = next(p for p in rec["placements"] if p["item"] == "Vase")
        self.assertEqual(vase["wrap"], "bubble")
        self.assertEqual(vase["clr"], 2.5)
        top = vase["z"] + vase["h"]
        for p in rec["placements"]:
            if p is vase:
                continue
            over = (p["x"] < vase["x"] + vase["l"] and vase["x"] < p["x"] + p["l"] and
                    p["y"] < vase["y"] + vase["w"] and vase["y"] < p["y"] + p["w"])
            self.assertFalse(over and abs(p["z"] - top) < 1e-6, f"{p['item']} rests on the vase")
        self.assertTrue(any("nothing on top" in s for s in rec["instructions"]))
        self.assertTrue(any("always get bubble wrap" in s for s in rec["instructions"]))

    def test_irregular_keeps_clearance_without_forcing_wrap(self):
        r = optimize([{"name": "Statue", "l": 20, "w": 15, "h": 35, "weight": 3,
                       "shape": "irregular", "this_side_up": True}])
        p = r["recommendation"]["placements"][0]
        self.assertEqual((p["wrap"], p["clr"]), ("none", 2.5))
        self.assertGreaterEqual(min(p["l"], p["w"]), 15 + 5)

    def test_round_items_report_real_fill(self):
        sq = optimize([{"name": "Tin", "l": 10, "w": 10, "h": 15, "weight": .3}])
        rd = optimize([{"name": "Tin", "l": 10, "w": 10, "h": 15, "weight": .3, "shape": "round"}])
        a, b = sq["recommendation"]["metrics"], rd["recommendation"]["metrics"]
        self.assertEqual(a["box"], b["box"])
        self.assertAlmostEqual(b["fill_ratio"] / a["fill_ratio"], 0.785, places=2)

    def test_double_box_adds_an_outer_box(self):
        items = [{"name": "Bowl", "l": 20, "w": 20, "h": 10, "weight": 1, "shape": "fragile"}]
        one = optimize(items)["recommendation"]
        two = optimize(items, settings={"double_box": True})["recommendation"]
        self.assertIsNone(one["outer_box"])
        m = two["metrics"]
        self.assertTrue(m["double_boxed"])
        self.assertEqual(two["outer_box"], m["outer_box"])
        self.assertGreater(m["board_kg"], one["metrics"]["board_kg"])
        self.assertGreater(m["cost"]["total"], one["metrics"]["cost"]["total"])
        inner = sorted(m["inner_cm"])
        outer = sorted(b for b in [next(x for x in list_boxes() if x["name"] == m["outer_box"])[k]
                                   for k in "lwh"])
        self.assertTrue(all(o >= i + 10 for i, o in zip(inner, outer)))
        self.assertTrue(any("inside the" in s for s in two["instructions"]))

    def test_double_box_ignored_without_fragile_items(self):
        r = optimize([{"name": "Book", "l": 24, "w": 16, "h": 3, "weight": .5}],
                     settings={"double_box": True})
        self.assertIsNone(r["recommendation"]["outer_box"])

    def test_double_box_falls_back_when_no_outer_fits(self):
        r = optimize([{"name": "Big vase", "l": 40, "w": 40, "h": 38, "weight": 4,
                       "shape": "fragile", "this_side_up": True}], settings={"double_box": True})
        self.assertIn("double_box_note", r)
        self.assertIsNotNone(r["recommendation"])
        self.assertIsNone(r["recommendation"]["outer_box"])

    def test_clothes_fit_a_mailer_side_by_side(self):
        items = [{"name": "Tee", "l": 30, "w": 22, "h": 2, "weight": .2, "qty": 3, "shape": "soft"},
                 {"name": "Hoodie", "l": 32, "w": 26, "h": 6, "weight": .6, "shape": "soft"},
                 {"name": "Beanie", "l": 20, "w": 18, "h": 4, "weight": .1, "shape": "soft"}]
        self.assertEqual(optimize(items)["recommendation"]["metrics"]["box"], "Poly mailer L")

    def test_unknown_shape_rejected(self):
        with self.assertRaises(ValueError):
            optimize([{"name": "X", "l": 5, "w": 5, "h": 5, "weight": 1, "shape": "liquid"}])


class ProductTests(unittest.TestCase):
    def setUp(self):
        import os, tempfile
        self.dir = tempfile.mkdtemp()
        os.environ["PACKOPT_PRODUCTS"] = os.path.join(self.dir, "p.json")

    def test_save_and_resolve(self):
        from packopt import products
        products.save({"name": "Ceramic Mug", "l": 12, "w": 9, "h": 10, "weight": 0.35,
                       "this_side_up": True, "wrap": "bubble", "sku": "MUG-01"})
        items = products.resolve([{"product": "ceramic  mug", "qty": 2}, {"product": "MUG-01"}])
        self.assertEqual(items[0]["qty"], 2)
        self.assertEqual(items[0]["wrap"], "bubble")
        self.assertEqual(items[1]["l"], 12)
        self.assertTrue(products.delete("Ceramic Mug"))
        with self.assertRaises(ValueError):
            products.resolve([{"product": "Ceramic Mug"}])


if __name__ == "__main__":
    unittest.main()
