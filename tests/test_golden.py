"""Python engine against the shared test orders in tests/golden/cases.json."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "golden"))
from generate import OUT, summarize  # noqa: E402

from packopt.engine import optimize  # noqa: E402


class GoldenTests(unittest.TestCase):
    def test_all_cases(self):
        cases = json.loads(OUT.read_text())
        self.assertGreaterEqual(len(cases), 50)
        for c in cases:
            with self.subTest(c["name"]):
                r = optimize(c["items"], settings=c["settings"], current_box=c["current"])
                self.assertEqual(summarize(r), c["expected"])


if __name__ == "__main__":
    unittest.main()
