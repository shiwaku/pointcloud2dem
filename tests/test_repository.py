"""Small public reference data and documentation checks. Standard library only."""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "validation" / "results"


def result(name):
    return json.loads((RESULTS / name).read_text(encoding="utf-8"))


class RepositoryTests(unittest.TestCase):
    def test_document_links(self):
        for doc in [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]:
            links = re.findall(r"\]\(([^)]+)\)", doc.read_text(encoding="utf-8"))
            for link in links:
                if link.startswith(("https://", "http://", "#")):
                    continue
                with self.subTest(doc=doc.name, link=link):
                    target = (doc.parent / link.split("#", 1)[0]).resolve()
                    self.assertTrue(target.is_relative_to(ROOT))
                    self.assertTrue(target.is_file())

    def test_original_counts(self):
        source = result("idw-sites.json")
        classes = [v["classes"] for v in source["files"].values()]
        self.assertEqual(len(classes), 4)
        self.assertEqual(sum(sum(c.values()) for c in classes), 234_672_435)
        reference = result("gmt-05m.json")
        self.assertEqual(sum(c["2"] for c in classes), reference["ground_points"])
        self.assertEqual(source["coverage"]["0.5"]["ground"], reference["ground"])

    def test_reference_grid_and_coverage(self):
        r = result("gmt-05m.json")
        self.assertEqual(
            (r["method"], r["resolution_m"], r["max_edge_m"]), ("gmt triangulate", 0.5, None)
        )
        self.assertEqual(
            (r["width"], r["height"], r["left"], r["top"]), (7002, 4877, -71500.5, 14438)
        )
        self.assertEqual(r["common"] + r["outside_dsm"], r["valid"])
        self.assertEqual(r["common"] + r["dsm_only"], r["dsm"])
        self.assertLessEqual(r["valid"] + r["dsm_only"], r["width"] * r["height"])
        self.assertLessEqual(r["above_1m_no_ground"], r["above_1m"])
        self.assertLessEqual(r["above_1m"], r["above"])
        self.assertLessEqual(r["above"], r["common"])
        self.assertEqual(set(r["sites"]), set("ABCD"))
        for site in r["sites"].values():
            self.assertLessEqual(site["above"], min(site["tin"], site["dsm"]))
            self.assertLessEqual(max(site["tin"], site["dsm"]), 40_000)

    def test_saitama_clipping_results(self):
        original = result("gmt-05m.json")
        step = original["resolution_m"]
        grid = {
            "crs": "EPSG:6677",
            "width": original["width"],
            "height": original["height"],
            "transform": [step, 0, original["left"], 0, -step, original["top"]],
        }
        for area, inside, removed in (
            ("11", 34_119_637, {"dem": 0, "dsm": 0}),
            ("11362", 21_004_322, {"dem": 3_689_796, "dsm": 2_557_546}),
        ):
            with self.subTest(area=area):
                report = result(f"clip-{area}.json")
                self.assertEqual(report["grid"], grid)
                self.assertEqual(report["rule"], "pixel center")
                self.assertEqual(report["inside_cells"], inside)
                selection = report["n03"]
                self.assertEqual(selection["prefectures"], ["11"])
                self.assertEqual(selection["municipalities"], [] if area == "11" else [area])
                self.assertIn("11362", selection["selected_codes"])
                self.assertTrue(all(c.startswith(area) for c in selection["selected_codes"]))
                for product, key in (("dem", "valid"), ("dsm", "dsm")):
                    counts = report["products"][product]
                    self.assertEqual(counts["before"], original[key])
                    self.assertEqual(counts["removed"], removed[product])
                    self.assertEqual(counts["after"], original[key] - removed[product])
                    self.assertLessEqual(counts["after"], inside)

    def test_reference_commands(self):
        cmds = result("gmt-commands.json")
        self.assertEqual(
            [cmd[0] for cmd in cmds], ["gmt", "gdal_translate", "gdalbuildvrt", "gdalwarp"]
        )
        self.assertEqual(cmds[0][1], "triangulate")
        self.assertIn("-I0.5", cmds[0])
        self.assertIn("-E-9999", cmds[0])
        self.assertIn("-i1,2,3", cmds[0])
        self.assertIn("-R-71500/-68000/12000/14437.5", cmds[0])
        tr = cmds[-1].index("-tr")
        self.assertEqual(cmds[-1][tr + 1 : tr + 6], ["0.5", "0.5", "-tap", "-r", "bilinear"])
