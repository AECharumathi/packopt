import unittest

from packopt.engine import optimize, pack_into, Box, Item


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
        self.assertEqual(r["recommendation"]["metrics"]["box"], "XS mailer")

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
                     settings={"cushion_cm": 2.5})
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
